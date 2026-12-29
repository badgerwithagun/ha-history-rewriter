"""The recorder's states and 5-minute statistics, and what a write to them must keep true.

Home Assistant has no API for writing them. How its database is reached is up to each subclass of RecorderTables.
"""

import statistics
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

HOUR = 3600
FIVE_MINUTES = 300
COMPILE_DELAY = 10
"""Seconds after a 5-minute period ends that the recorder compiles it, as created_ts records."""


@dataclass(frozen=True)
class Table:
    name: str
    id_column: str
    time_column: str | None = None


STATES = Table("states", "state_id", "last_updated_ts")
STATE_ATTRIBUTES = Table("state_attributes", "attributes_id")
HOURLY_ROWS = Table("statistics", "id", "start_ts")
FIVE_MINUTE_ROWS = Table("statistics_short_term", "id", "start_ts")


class RecorderError(Exception):
    pass


@dataclass
class Snapshot:
    """A statistic's 5-minute rows and its entity's recorded states from start until end: whole rows, every column."""

    statistic_id: str
    start: datetime
    end: datetime
    five_minute_rows: list[dict] = field(default_factory=list)
    states: list[dict] = field(default_factory=list)

    @property
    def last_row_end(self) -> datetime:
        """Or its start, if it has no 5-minute rows."""
        starts = [row["start_ts"] for row in self.five_minute_rows]
        return datetime.fromtimestamp(max(starts) + FIVE_MINUTES, timezone.utc) if starts else self.start

    def to_json(self) -> dict:
        """With binary columns such as a state's context ID as {"hex": ...}."""
        def encode(rows):
            return [{key: {"hex": value.hex()} if isinstance(value, bytes) else value for key, value in row.items()}
                    for row in rows]

        return {"statistic_id": self.statistic_id, "start": self.start.isoformat(), "end": self.end.isoformat(),
                "five_minute_rows": encode(self.five_minute_rows), "states": encode(self.states)}

    @classmethod
    def from_json(cls, saved: dict) -> "Snapshot":
        def decode(rows):
            return [{key: bytes.fromhex(value["hex"]) if isinstance(value, dict) else value
                     for key, value in row.items()} for row in rows]

        return cls(saved["statistic_id"], datetime.fromisoformat(saved["start"]), datetime.fromisoformat(saved["end"]),
                   decode(saved["five_minute_rows"]), decode(saved["states"]))


def first_whole_hour(at: datetime) -> datetime:
    hour = at.replace(minute=0, second=0, microsecond=0)
    return hour if hour == at else hour + timedelta(hours=1)


class RecorderTables(ABC):
    """Rows are whole, as dicts by column name. A subclass moves them; the rules for changing them are here."""

    @abstractmethod
    def last_compile(self) -> datetime | None:
        """The start of the last 5 minutes the recorder has compiled, or None if it has compiled none."""

    @abstractmethod
    def transaction(self) -> AbstractContextManager:
        """What is written in it is all committed, or none of it is."""

    @abstractmethod
    def find_statistic(self, statistic_id: str) -> dict | None:
        """Its row of statistics_meta."""

    @abstractmethod
    def find_entity(self, entity_id: str) -> int | None:
        """Its metadata_id in states_meta."""

    @abstractmethod
    def rows(
        self, table: Table, metadata_id: int, start: float | None = None, end: float | None = None,
        *, newest_first: bool = False, limit: int | None = None,
    ) -> list[dict]:
        """Those of one statistic or entity from start until end, by time."""

    @abstractmethod
    def rows_by_id(self, table: Table, ids: Iterable[int]) -> dict[int, dict]: ...

    @abstractmethod
    def insert_rows(self, table: Table, rows: list[dict]):
        """In order. A row without an ID is given one."""

    @abstractmethod
    def update_rows(self, table: Table, rows: list[dict]):
        """Replaces the rows with these rows' IDs."""

    @abstractmethod
    def delete_rows(self, table: Table, ids: Iterable[int]): ...

    @abstractmethod
    def unlink_states(self, state_ids: Iterable[int]):
        """Clears the old_state_id of the states that have any of these."""

    @abstractmethod
    def add_to_sums(self, table: Table, metadata_id: int, start: float, amount: float):
        """In every row from start on."""

    def compiled_until(self) -> datetime | None:
        start = self.last_compile()
        return None if start is None else start + timedelta(seconds=FIVE_MINUTES)

    def statistic_metadata_id(self, statistic_id: str) -> int:
        row = self.find_statistic(statistic_id)
        if row is None:
            raise RecorderError(f"The recorder has no statistics for {statistic_id}")
        return row["id"]

    def holds_rows(self, statistic_id: str) -> bool:
        """Whether the statistic has any hourly or 5-minute row."""
        row = self.find_statistic(statistic_id)
        return row is not None and any(self.rows(table, row["id"], limit=1) for table in (HOURLY_ROWS, FIVE_MINUTE_ROWS))

    def five_minute_rows(self, statistic_id: str, start: datetime, end: datetime) -> list[dict]:
        """Those starting from start until end, oldest first."""
        row = self.find_statistic(statistic_id)
        return self.rows(FIVE_MINUTE_ROWS, row["id"], start.timestamp(), end.timestamp()) if row else []

    def states(self, entity_id: str, start: datetime, end: datetime) -> list[dict]:
        """Those recorded from start until end, oldest first."""
        return self._states(entity_id, start.timestamp(), end.timestamp())

    def snapshot(self, statistic_id: str, start: datetime, end: datetime) -> Snapshot:
        return Snapshot(statistic_id, start, end, self.five_minute_rows(statistic_id, start, end),
                        self.states(statistic_id, start, end))

    def last_state_before(self, entity_id: str, at: datetime) -> dict | None:
        return next(iter(self._states(entity_id, None, at.timestamp(), newest_first=True, limit=1)), None)

    def latest_state(self, entity_id: str) -> dict | None:
        return next(iter(self._states(entity_id, newest_first=True, limit=1)), None)

    def _states(self, entity_id: str, *period: float | None, **options) -> list[dict]:
        metadata_id = self.find_entity(entity_id)
        return [] if metadata_id is None else self.rows(STATES, metadata_id, *period, **options)

    def update(self, states: list[dict], five_minute_rows: list[dict]) -> float:
        """Puts each state and row back whole under its id, in one transaction; returns its seconds."""
        started = time.monotonic()
        with self.transaction():
            self.update_rows(FIVE_MINUTE_ROWS, five_minute_rows)
            self.update_rows(STATES, states)
        return time.monotonic() - started

    def replace(
        self, snapshot: Snapshot, hours_from: datetime | None = None, rows_end: datetime | None = None
    ) -> float:
        """Makes the snapshot's period hold exactly its rows and states, in one transaction; returns its seconds.

        Rows and states with an id are put back whole under it; those without get a new one.
        The entity's latest state keeps its id: see _keeping_latest_id. A state that pointed at one the snapshot leaves
        out is linked to the state before it instead. So is the first state after the period, if it pointed at the
        state before it.
        With hours_from, 5-minute rows after the period, such as the recorder compiled while a run to now was
        replaying, carry on from its last sum, and any hours compiled from hours_from on are brought in line with
        their 5-minute rows. Without it, later rows are left alone.
        rows_end is where the period ends for 5-minute rows, if that is before the snapshot's end.
        """
        started = time.monotonic()
        rows_end = rows_end or snapshot.end
        with self.transaction():
            current = self.snapshot(snapshot.statistic_id, snapshot.start, snapshot.end)
            states = self._keeping_latest_id(snapshot, current)
            current_state_ids = _ids(STATES, current.states)
            current_rows = [row for row in current.five_minute_rows if row["start_ts"] < rows_end.timestamp()]
            next_state = next(iter(self._states(snapshot.statistic_id, snapshot.end.timestamp(), limit=1)), None)
            replaced_ids = current_state_ids | _ids(STATES, states)
            next_state_follows_period = next_state is not None and (
                # unlink_states clears a link to a state the snapshot removes or puts back
                next_state["old_state_id"] in replaced_ids
                # A link to the state before it follows the period's new last state. A null link, as a purge leaves
                # it, stays null.
                or (next_state["old_state_id"] is not None
                    and next_state["old_state_id"] == self._state_id_before(snapshot.statistic_id, next_state))
            )
            # A later state may point at one removed as the state before it
            self.unlink_states(replaced_ids)
            self.delete_rows(STATES, replaced_ids)
            self.delete_rows(
                FIVE_MINUTE_ROWS,
                _ids(FIVE_MINUTE_ROWS, current_rows) | _ids(FIVE_MINUTE_ROWS, snapshot.five_minute_rows),
            )
            self.insert_rows(FIVE_MINUTE_ROWS, snapshot.five_minute_rows)
            self._insert_states(states)
            self._link_past_removed(snapshot.statistic_id, states, current_state_ids - _ids(STATES, states))
            if next_state_follows_period:
                state_id_before = self._state_id_before(snapshot.statistic_id, next_state)
                self.update_rows(STATES, [next_state | {"old_state_id": state_id_before}])
            if hours_from is not None:
                shift = self._carry_sums_on(current_rows, snapshot.five_minute_rows, rows_end)
                self._restate_hours(snapshot.statistic_id, hours_from, rows_end, shift)
        return time.monotonic() - started

    def _insert_states(self, states: list[dict]):
        """Without their links to states and attributes that have been purged."""
        # Those with an ID first, or one without could be given it
        ordered = sorted(states, key=lambda state: (state.get("state_id") is None, state["last_updated_ts"]))
        restored = _ids(STATES, states)
        present = set(self.rows_by_id(STATES, _values("old_state_id", states) - restored))
        attributes = self.rows_by_id(STATE_ATTRIBUTES, _values("attributes_id", states)).keys()
        rows, linked_later = [], []
        for state in ordered:
            old_state_id, attributes_id = state.get("old_state_id"), state.get("attributes_id")
            row = state | {
                "old_state_id": old_state_id if old_state_id in present else None,
                "attributes_id": attributes_id if attributes_id in attributes else None,
            }
            rows.append(row)
            if old_state_id in restored - present:
                # The clock stepped back between the two, so the older state has the later time
                linked_later.append(row | {"old_state_id": old_state_id})
            present.add(state.get("state_id"))
        self.insert_rows(STATES, rows)
        self.update_rows(STATES, linked_later)

    def _link_past_removed(self, entity_id: str, states: list[dict], removed: set[int]):
        """Links each state that pointed at a removed one to the state now before it."""
        pointing = _ids(STATES, [state for state in states if state.get("old_state_id") in removed])
        self.update_rows(
            STATES,
            [row | {"old_state_id": self._state_id_before(entity_id, row)}
             for row in self.rows_by_id(STATES, pointing).values()],
        )

    def _state_id_before(self, entity_id: str, state: dict) -> int | None:
        before = self.last_state_before(entity_id, datetime.fromtimestamp(state["last_updated_ts"], timezone.utc))
        return before["state_id"] if before else None

    def _carry_sums_on(self, old_rows: list[dict], new_rows: list[dict], end: datetime) -> float:
        """Shifts the sums of the rows from end on by the change in the last row's sum, so they carry on from it.

        Returns the shift.
        """
        new_sums = [row for row in new_rows if row.get("sum") is not None]
        if not new_sums:
            return 0.0
        last = max(new_sums, key=lambda row: row["start_ts"])
        old = next(
            (row for row in old_rows if row["start_ts"] == last["start_ts"] and row.get("sum") is not None), None
        )
        if old is None or last["sum"] == old["sum"]:
            return 0.0
        shift = last["sum"] - old["sum"]
        self.add_to_sums(FIVE_MINUTE_ROWS, last["metadata_id"], end.timestamp(), shift)
        return shift

    def _restate_hours(self, statistic_id: str, hours_from: datetime, rows_end: datetime, shift: float):
        """shift is what the sums of the 5-minute rows from rows_end on have been shifted by."""
        metadata_id = self.statistic_metadata_id(statistic_id)
        end = rows_end.timestamp()
        restated = []
        for hour in self.rows(HOURLY_ROWS, metadata_id, hours_from.timestamp(), end):
            start = hour["start_ts"]
            rows = self.rows(FIVE_MINUTE_ROWS, metadata_id, start, start + HOUR)
            if rows and (rows[-1]["start_ts"] >= end or end >= start + HOUR):
                restated.append(hour | _summary(rows))
            elif hour["sum"] is not None:
                # The rest of the hour's 5-minute rows have been purged
                restated.append(hour | {"sum": hour["sum"] + shift})
        self.update_rows(HOURLY_ROWS, restated)
        self.add_to_sums(HOURLY_ROWS, metadata_id, max(end, hours_from.timestamp()), shift)

    def _keeping_latest_id(self, snapshot: Snapshot, current: Snapshot) -> list[dict]:
        """The snapshot's states, one of them under the id of the entity's latest state, if that is to be replaced.

        Home Assistant remembers that id and links the entity's next state to it. If it's gone, the commit that holds
        the next state fails, and the states in it are lost. With no states in the snapshot, the latest one stays, at
        the value the entity had before the period, if known.
        """
        latest = self.latest_state(snapshot.statistic_id)
        if latest is None or latest["state_id"] not in _ids(STATES, current.states):
            return snapshot.states
        if latest["state_id"] in _ids(STATES, snapshot.states):
            return snapshot.states
        if snapshot.states:
            *earlier, last = sorted(snapshot.states, key=lambda state: state["last_updated_ts"])
            return [*earlier, last | {"state_id": latest["state_id"]}]
        before = self.last_state_before(snapshot.statistic_id, snapshot.start)
        if before is None:
            return [latest]
        return [latest | {"state": before["state"], "attributes_id": before["attributes_id"], "old_state_id": None}]


def _values(column: str, rows: list[dict]) -> set:
    return {row[column] for row in rows if row.get(column) is not None}


def _ids(table: Table, rows: list[dict]) -> set[int]:
    return _values(table.id_column, rows)


def _summary(rows: list[dict]) -> dict:
    """An hour's values from its 5-minute rows, as the recorder compiles them."""
    def combine(function, column):
        values = [row[column] for row in rows if row[column] is not None]
        return function(values) if values else None

    return {
        "mean": combine(statistics.fmean, "mean"), "min": combine(min, "min"), "max": combine(max, "max"),
        **{name: rows[-1][name] for name in ("state", "sum", "last_reset_ts")},
    }


def new_five_minute_row(metadata_id: int, start: datetime, values: dict) -> dict:
    """A row the recorder would have compiled for the 5 minutes from start."""
    return {"metadata_id": metadata_id, "start_ts": start.timestamp(),
            "created_ts": start.timestamp() + FIVE_MINUTES + COMPILE_DELAY, **values}


def new_state(like: dict, state: str, at: datetime) -> dict:
    """A state recorded at at, with the metadata and attributes of the state like."""
    return {"metadata_id": like["metadata_id"], "attributes_id": like["attributes_id"], "origin_idx": like["origin_idx"],
            "state": state, "last_updated_ts": at.timestamp()}


def saved_snapshot(tables: RecorderTables, backup: dict) -> Snapshot:
    """What a backup holds of the recorder's database.

    The first remaps saved only some columns, and only what they changed: the rest is as it is now.
    """
    saved = backup["recorder"]
    if not is_first_format(saved):
        return Snapshot.from_json(saved)
    start, end = (datetime.fromisoformat(time) for time in (backup["period_start"], saved["cutoff"]))
    snapshot = tables.snapshot(saved["statistic_id"], start, end)
    values = {
        row_id: {"mean": mean, "min": low, "max": high, "sum": total}
        for row_id, mean, low, high, total in saved["five_minute_rows"]
    }
    states = {state_id: {"state": state} for state_id, state in saved["states"]}
    snapshot.five_minute_rows = [row | values.get(row["id"], {}) for row in snapshot.five_minute_rows]
    snapshot.states = [state | states.get(state["state_id"], {}) for state in snapshot.states]
    return snapshot


def is_first_format(saved: dict) -> bool:
    return "start" not in saved


def restore_first_format(tables: RecorderTables, saved: dict):
    """The first remaps saved [state_id, state] and [id, mean, min, max, sum] only: the rest of each is as it is."""
    rows = tables.rows_by_id(FIVE_MINUTE_ROWS, [row[0] for row in saved["five_minute_rows"]])
    states = tables.rows_by_id(STATES, [state[0] for state in saved["states"]])
    tables.update(
        [states[state_id] | {"state": state} for state_id, state in saved["states"] if state_id in states],
        [rows[row_id] | {"mean": mean, "min": low, "max": high, "sum": total}
         for row_id, mean, low, high, total in saved["five_minute_rows"] if row_id in rows],
    )
