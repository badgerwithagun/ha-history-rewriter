"""The recorder's SQLite database, read and written directly: Home Assistant has no API for recorded states or
5-minute statistics.

Home Assistant writes to the same database. A write here takes the database's write lock, so the recorder's own
commits wait for it, and can fail if it is held for long: each write is one short transaction.
"""

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

CLEAR_TIMEOUT = 60
"""Seconds to wait for the recorder to carry out a clear Home Assistant has queued."""
HOUR = 3600
FIVE_MINUTES = 300
COMPILE_DELAY = 10
"""Seconds after a 5-minute period ends that the recorder compiles it, as created_ts records."""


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


class RecorderDatabase:
    def __init__(self, path: Path, timeout: float = 60):
        if not Path(path).is_file():
            raise RecorderError(f"No recorder database at {path}")
        self.connection = sqlite3.connect(path, timeout=timeout)
        self.connection.row_factory = sqlite3.Row

    def five_minute_rows(self, statistic_id: str, start: datetime, end: datetime) -> list[dict]:
        """Whole rows starting from start until end, oldest first."""
        return [dict(row) for row in self.connection.execute(
            """select t.* from statistics_short_term t join statistics_meta m on m.id = t.metadata_id
               where m.statistic_id = ? and t.start_ts >= ? and t.start_ts < ? order by t.start_ts""",
            (statistic_id, start.timestamp(), end.timestamp()),
        )]

    def states(self, entity_id: str, start: datetime, end: datetime) -> list[dict]:
        """Whole states recorded from start until end, oldest first."""
        return [dict(row) for row in self.connection.execute(
            """select s.* from states s join states_meta m using (metadata_id)
               where m.entity_id = ? and s.last_updated_ts >= ? and s.last_updated_ts < ?
               order by s.last_updated_ts""",
            (entity_id, start.timestamp(), end.timestamp()),
        )]

    def snapshot(self, statistic_id: str, start: datetime, end: datetime) -> Snapshot:
        return Snapshot(statistic_id, start, end, self.five_minute_rows(statistic_id, start, end),
                        self.states(statistic_id, start, end))

    def last_state_before(self, entity_id: str, at: datetime) -> dict | None:
        row = self.connection.execute(
            """select s.* from states s join states_meta m using (metadata_id)
               where m.entity_id = ? and s.last_updated_ts < ? order by s.last_updated_ts desc limit 1""",
            (entity_id, at.timestamp()),
        ).fetchone()
        return dict(row) if row else None

    def latest_state(self, entity_id: str) -> dict | None:
        row = self.connection.execute(
            """select s.* from states s join states_meta m using (metadata_id)
               where m.entity_id = ? order by s.last_updated_ts desc limit 1""",
            (entity_id,),
        ).fetchone()
        return dict(row) if row else None

    def statistic_metadata_id(self, statistic_id: str) -> int:
        row = self.connection.execute("select id from statistics_meta where statistic_id = ?", (statistic_id,)).fetchone()
        if row is None:
            raise RecorderError(f"The recorder has no statistics for {statistic_id}")
        return row[0]

    def wait_until_cleared(self, statistic_id: str, start: datetime, end: datetime, timeout: float = CLEAR_TIMEOUT):
        """Home Assistant queues a clear and answers before the recorder has made it: rows written sooner are lost."""
        deadline = time.monotonic() + timeout
        while self.five_minute_rows(statistic_id, start, end):
            if time.monotonic() > deadline:
                raise RecorderError(
                    f"The recorder hadn't cleared {statistic_id}'s 5-minute rows from {start.isoformat()} after "
                    f"{timeout} seconds, so they weren't written"
                )
            time.sleep(0.5)

    def update(self, states: list[dict], five_minute_rows: list[dict]) -> float:
        """Puts each state and row back whole under its id, in one transaction; returns its seconds."""
        started = time.monotonic()
        with self._transaction():
            _put(self.connection, "statistics_short_term", five_minute_rows)
            _put(self.connection, "states", states)
        return time.monotonic() - started

    def replace(self, snapshot: Snapshot, hours_from: datetime | None = None) -> float:
        """Makes the snapshot's period hold exactly its rows and states, in one transaction; returns its seconds.

        Rows and states with an id are put back whole under it; those without get a new one. 5-minute rows after the
        period, such as the recorder compiled while a run to now was replaying, carry on from its last sum.
        The entity's latest state keeps its id: see _keeping_latest_id. A state that pointed at one the snapshot leaves
        out is linked to the state before it instead.
        Any hours the recorder has compiled from hours_from on are brought in line with their 5-minute rows.
        """
        started = time.monotonic()
        with self._transaction():
            current = self.snapshot(snapshot.statistic_id, snapshot.start, snapshot.end)
            states = self._keeping_latest_id(snapshot, current)
            state_ids = [(state["state_id"],) for state in current.states]
            next_state = self._state_after(snapshot.statistic_id, snapshot.end)
            # A later state may point at one removed as the state before it
            self.connection.executemany("update states set old_state_id = null where old_state_id = ?", state_ids)
            self.connection.executemany("delete from states where state_id = ?", state_ids)
            self.connection.executemany(
                "delete from statistics_short_term where id = ?", [(row["id"],) for row in current.five_minute_rows]
            )
            _put(self.connection, "statistics_short_term", snapshot.five_minute_rows)
            _put(self.connection, "states", states)
            removed = {state_id for (state_id,) in state_ids} - {state.get("state_id") for state in states}
            for state in states:
                if state.get("state_id") is not None and state.get("old_state_id") in removed:
                    self._link_to_state_before(state)
            if next_state and (next_state["old_state_id"],) in state_ids:
                self._link_to_state_before(next_state)
            shift = _carry_sums_on(self.connection, current.five_minute_rows, snapshot.five_minute_rows, snapshot.end)
            if hours_from is not None:
                self._restate_hours(snapshot, hours_from, shift)
        return time.monotonic() - started

    @contextmanager
    def _transaction(self):
        try:
            self.connection.execute("begin immediate")
            yield
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def _restate_hours(self, snapshot: Snapshot, hours_from: datetime, shift: float):
        """shift is what the sums of the 5-minute rows after the snapshot have been shifted by."""
        metadata_id = self.statistic_metadata_id(snapshot.statistic_id)
        end = snapshot.end.timestamp()
        overlapping = self.connection.execute(
            "select id, start_ts from statistics where metadata_id = ? and start_ts >= ? and start_ts < ?",
            (metadata_id, hours_from.timestamp(), end),
        ).fetchall()
        for hour_id, start in overlapping:
            rows = self.connection.execute(
                """select * from statistics_short_term where metadata_id = ? and start_ts >= ? and start_ts < ?
                   order by start_ts""", (metadata_id, start, start + HOUR),
            ).fetchall()
            if rows and (rows[-1]["start_ts"] >= end or end >= start + HOUR):
                self.connection.execute(
                    """update statistics set (mean, min, max) =
                           (select avg(mean), min(min), max(max) from statistics_short_term
                            where metadata_id = ? and start_ts >= ? and start_ts < ?),
                           state = ?, sum = ?, last_reset_ts = ?
                       where id = ?""",
                    (metadata_id, start, start + HOUR,
                     rows[-1]["state"], rows[-1]["sum"], rows[-1]["last_reset_ts"], hour_id),
                )
            else:
                # The rest of the hour's 5-minute rows have been purged
                self.connection.execute("update statistics set sum = sum + ? where id = ?", (shift, hour_id))
        self.connection.execute(
            "update statistics set sum = sum + ? where metadata_id = ? and start_ts >= ?",
            (shift, metadata_id, max(end, hours_from.timestamp())),
        )

    def _state_after(self, entity_id: str, at: datetime) -> dict | None:
        row = self.connection.execute(
            """select s.* from states s join states_meta m using (metadata_id)
               where m.entity_id = ? and s.last_updated_ts >= ? order by s.last_updated_ts limit 1""",
            (entity_id, at.timestamp()),
        ).fetchone()
        return dict(row) if row else None

    def _link_to_state_before(self, state: dict):
        self.connection.execute(
            """update states set old_state_id = (
                   select state_id from states where metadata_id = :metadata_id and last_updated_ts < :last_updated_ts
                   order by last_updated_ts desc limit 1
               ) where state_id = :state_id""",
            {name: state[name] for name in ("state_id", "metadata_id", "last_updated_ts")},
        )

    def _keeping_latest_id(self, snapshot: Snapshot, current: Snapshot) -> list[dict]:
        """The snapshot's states, one of them under the id of the entity's latest state, if that is to be replaced.

        Home Assistant remembers that id and links the entity's next state to it. If it's gone, the commit that holds
        the next state fails, and the states in it are lost. With no states in the snapshot, the latest one stays, at
        the value the entity had before the period, if known.
        """
        latest = self.latest_state(snapshot.statistic_id)
        if latest is None or latest["state_id"] not in {state["state_id"] for state in current.states}:
            return snapshot.states
        if latest["state_id"] in {state.get("state_id") for state in snapshot.states}:
            return snapshot.states
        if snapshot.states:
            *earlier, last = sorted(snapshot.states, key=lambda state: state["last_updated_ts"])
            # First, or a state without an id could be given this one
            return [last | {"state_id": latest["state_id"]}, *earlier]
        before = self.last_state_before(snapshot.statistic_id, snapshot.start)
        if before is None:
            return [latest]
        return [latest | {"state": before["state"], "attributes_id": before["attributes_id"], "old_state_id": None}]


def _carry_sums_on(
    connection: sqlite3.Connection, old_rows: list[dict], new_rows: list[dict], end: datetime
) -> float:
    """Shifts the sums of the rows from end on by the change in the last row's sum, so they carry on from it.

    Returns the shift.
    """
    new_sums = [row for row in new_rows if row.get("sum") is not None]
    if not new_sums:
        return 0.0
    last = max(new_sums, key=lambda row: row["start_ts"])
    old = next((row for row in old_rows if row["start_ts"] == last["start_ts"] and row.get("sum") is not None), None)
    if old is None or last["sum"] == old["sum"]:
        return 0.0
    shift = last["sum"] - old["sum"]
    connection.execute(
        "update statistics_short_term set sum = sum + ? where metadata_id = ? and start_ts >= ?",
        (shift, last["metadata_id"], end.timestamp()),
    )
    return shift


def new_five_minute_row(metadata_id: int, start: datetime, values: dict) -> dict:
    """A row the recorder would have compiled for the 5 minutes from start."""
    return {"metadata_id": metadata_id, "start_ts": start.timestamp(),
            "created_ts": start.timestamp() + FIVE_MINUTES + COMPILE_DELAY, **values}


def new_state(like: dict, state: str, at: datetime) -> dict:
    """A state recorded at at, with the metadata and attributes of the state like."""
    return {"metadata_id": like["metadata_id"], "attributes_id": like["attributes_id"], "origin_idx": like["origin_idx"],
            "state": state, "last_updated_ts": at.timestamp()}


def open_database(recorder: Path | RecorderDatabase) -> RecorderDatabase:
    return recorder if isinstance(recorder, RecorderDatabase) else RecorderDatabase(recorder)


def restore_snapshot(recorder: Path | RecorderDatabase, saved: dict, cleared_until: datetime | None = None) -> int:
    """Puts back a snapshot, as Snapshot.to_json gives it; states and rows purged since are gone. Returns how many it
    put back.

    cleared_until: Home Assistant has just been asked to clear the period up to then, so wait for that first.
    """
    database = open_database(recorder)
    if "start" not in saved:
        return _restore_first_format(database, saved)
    snapshot = Snapshot.from_json(saved)
    if cleared_until is not None:
        # Only whole hours are cleared: replace deletes the rows before them itself
        database.wait_until_cleared(
            snapshot.statistic_id, first_whole_hour(snapshot.start), min(snapshot.end, cleared_until)
        )
    database.replace(snapshot, hours_from=cleared_until)
    return len(snapshot.states) + len(snapshot.five_minute_rows)


def _restore_first_format(database: RecorderDatabase, saved: dict) -> int:
    """The first remaps saved [state_id, state] and [id, mean, min, max, sum] only: the rest of each is as it is."""
    def current(table, key, ids):
        if not ids:
            return {}
        query = f"select * from {table} where {key} in ({', '.join('?' * len(ids))})"
        return {row[key]: dict(row) for row in database.connection.execute(query, ids)}

    rows = current("statistics_short_term", "id", [row[0] for row in saved["five_minute_rows"]])
    states = current("states", "state_id", [state[0] for state in saved["states"]])
    restored_rows = [rows[row_id] | {"mean": mean, "min": low, "max": high, "sum": total}
                     for row_id, mean, low, high, total in saved["five_minute_rows"] if row_id in rows]
    restored_states = [states[state_id] | {"state": state} for state_id, state in saved["states"] if state_id in states]
    database.update(restored_states, restored_rows)
    return len(restored_rows) + len(restored_states)


def _put(connection: sqlite3.Connection, table: str, rows: list[dict]):
    """Inserts each row, replacing any with the same id."""
    for row in rows:
        connection.execute(
            f"insert or replace into {table} ({', '.join(row)}) values ({', '.join(':' + column for column in row)})",
            row,
        )
