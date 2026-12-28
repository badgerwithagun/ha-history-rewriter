"""Replaces a period of a template sensor's statistics with its replay, after backing up the rows it replaces."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, TextIO
from zoneinfo import ZoneInfo

from .backup import (
    CIRCULAR_MEAN,
    PendingLog,
    append_to_log,
    backup_id,
    export_statistic,
    legacy_backup_name,
    read_log,
    read_statistic,
    replace_from_backup,
    write_backup,
)
from .reader import EARLIEST, HistoryReader, HomeAssistantError, UnknownStatisticError
from .recorder import (
    RecorderTables, Snapshot, is_first_format, new_five_minute_row, new_state, restore_first_format,
)

if TYPE_CHECKING:
    # Replay needs the homeassistant package and PyYAML; undo and remap, which share this module, don't
    from .backtest import BacktestResult
    from .settings import SettingsSection
    from .writer import HistoryWriter

MEASUREMENT_FIELDS = ("mean", "min", "max")
SUM_FIELDS = ("state", "sum")
CYCLES = ("hourly", "daily", "weekly", "monthly", "quarterly", "yearly")
"""The utility meter cycles emulated, which reset on the hour; an offset or cron pattern isn't."""
RECORDER_MARGIN = timedelta(minutes=15)
"""Hours that ended more recently may still be being compiled by the recorder, which would overwrite them."""
COMPILED_AFTER = timedelta(seconds=20)
"""The recorder has compiled a 5-minute period, and an hour, by this long after it ends."""
"""Before any statistic: where the search for the row before a period ends."""


class RewriteError(Exception):
    pass


@dataclass(frozen=True, kw_only=True)
class StatisticWrite:
    statistic_id: str
    period_end: datetime
    """The end of the period replaced, earlier than asked if that was less than 15 minutes ago."""
    overwritten_hours: list[datetime]
    new_hours: list[datetime]
    cleared_hours: list[datetime]
    """Hours with rows that the replay leaves blank, such as where an input lacks statistics: they're cleared."""
    backup_id: str | None
    """Names the backup in the log; None in a dry run."""
    sum_adjustment: float | None = None
    """Added to the sum of every row after the last hour written, so the later sums carry on from the new sum."""
    refusals: list[str] = field(default_factory=list)
    """Why writing would be refused, for a dry run."""
    five_minute_rows: int = 0
    """5-minute rows the recorder's database holds for the hours replayed from states, afterwards."""
    states: int = 0
    """Recorded states it holds for those hours, afterwards."""
    recorder_seconds: float | None = None
    """How long the recorder's database was locked for the write."""


@dataclass(frozen=True)
class UtilityMeter:
    """A utility meter of the template sensor: its sum follows each rise of the new sum, its state resets each cycle.

    cycle is None, hourly, daily, weekly, monthly, quarterly or yearly, without an offset.
    """

    statistic_id: str
    cycle: str | None = None

    def __post_init__(self):
        if self.cycle not in (None, *CYCLES):
            raise ValueError(f"Unsupported utility meter cycle {self.cycle!r}: use one of {', '.join(CYCLES)}")

    def increment(self, sum_change: float, hour: datetime) -> float:
        return max(sum_change, 0.0)

    def cycle_start(self, local_time: datetime) -> datetime | None:
        if self.cycle is None:
            return None
        midnight = local_time.replace(hour=0, minute=0, second=0, microsecond=0)
        starts = {
            "hourly": lambda: local_time.replace(minute=0, second=0, microsecond=0),
            "daily": lambda: midnight,
            "weekly": lambda: midnight - timedelta(days=midnight.weekday()),
            "monthly": lambda: midnight.replace(day=1),
            "quarterly": lambda: midnight.replace(day=1, month=(midnight.month - 1) // 3 * 3 + 1),
            "yearly": lambda: midnight.replace(day=1, month=1),
        }
        return starts[self.cycle]()


@dataclass(frozen=True)
class EnergyCost:
    """The Energy dashboard's cost sum for the template sensor, at a fixed price per unit or at each hour's mean of
    a price sensor's statistics (prices holds them once read)."""

    statistic_id: str
    price: float | None = None
    price_entity: str | None = None
    prices: dict[datetime, float] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self):
        if (self.price is None) == (self.price_entity is None):
            raise ValueError("An energy cost takes a fixed price or a price sensor, not both or neither")

    def increment(self, sum_change: float, hour: datetime) -> float:
        if not sum_change:
            return 0.0
        return (self.price if self.price is not None else self.prices[hour]) * sum_change

    def cycle_start(self, local_time: datetime) -> None:
        return None


@dataclass
class StatisticPlan:
    """How a statistic's period is replaced: its rows, the rows it had, and the row before the period."""

    statistic_id: str
    period_start: datetime
    period_end: datetime
    rows: dict[datetime, dict]
    has_sum: bool
    existing_rows: dict[datetime, dict]
    row_before: dict | None
    derived_from: str | None = None

    @property
    def new_hours(self) -> list[datetime]:
        return [hour for hour in self.rows if hour not in self.existing_rows]

    @property
    def overwritten_hours(self) -> list[datetime]:
        return [hour for hour in self.rows if hour in self.existing_rows]

    @property
    def cleared_hours(self) -> list[datetime]:
        return [hour for hour in sorted(self.existing_rows) if hour not in self.rows]

    @property
    def shift_start(self) -> datetime:
        return max(self.rows) + timedelta(hours=1) if self.rows else self.period_start

    @property
    def sum_adjustment(self) -> float | None:
        """Later rows carried on from the last old sum up to the last hour written: they carry on from the new one.

        So a blank hour's change, old or new, is counted in the next row, as when the recorder wasn't recording.
        """
        if not self.has_sum:
            return None
        before = self.row_before or {}
        if self.rows:
            last_hour = max(self.rows)
            new_sum = self.rows[last_hour]["sum"]
            old_hours = [hour for hour in self.existing_rows if hour <= last_hour]
        else:
            new_sum = before.get("sum") or 0.0
            old_hours = list(self.existing_rows)
        old_sum = self.existing_rows[max(old_hours)]["sum"] if old_hours else before.get("sum") or 0.0
        return new_sum - old_sum


@dataclass(frozen=True, kw_only=True)
class ReplayedStates:
    """The recent hours replayed from recorded states, as a BacktestResult holds them."""

    timeline: list[tuple[datetime, float | None]]
    five_minute_rows: dict[datetime, dict]
    end: datetime


@dataclass(frozen=True, kw_only=True)
class RewritePlan:
    """What a rewrite would write: plain data, so it can be made in one process and applied in another."""

    statistics: list[StatisticPlan]
    """The template sensor's, then each derived statistic's."""
    replayed_states: ReplayedStates | None
    backtest: BacktestResult | None = None
    """The replay it was made from; None in a plan read back from JSON."""
    to_now: bool
    """Whether 5-minute rows and states are replaced past the last hour, up to the end of replayed_states."""
    template_sha256: str
    refusals: dict[str, list[str]]
    """Why applying would be refused, by statistic."""

    @property
    def target(self) -> StatisticPlan:
        return self.statistics[0]


def on_the_hour(name: str, at: datetime, error: type[RewriteError] = RewriteError) -> datetime:
    """The period's start or end in UTC, where statistics' hours start on the hour: in India they start at half past."""
    hour = at.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if hour != at:
        before, after = (time.astimezone(at.tzinfo).isoformat() for time in (hour, hour + timedelta(hours=1)))
        raise error(
            f"The period's {name} must be on the hour in UTC, as statistics are hourly: "
            f"use {before} or {after}, not {at.isoformat()}"
        )
    return hour


def plan_rewrite(
    reader: HistoryReader,
    template: str,
    period_start: datetime,
    period_end: datetime | None,
    *,
    settings: list[SettingsSection] | None = None,
    sensor: str | None = None,
    statistics_only: bool = False,
    derived: list[UtilityMeter | EnergyCost] | None = None,
    now: datetime | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> RewritePlan:
    """Replaces the period's rows with the replay's: hours it leaves blank end up empty.

    A period ending less than 15 minutes before now ends at the hour before instead. A sum carries on from the row
    before the period, and rows after it carry on from the new sum. derived statistics are replaced from the
    template sensor's new sum over the same period.
    A period_end of None runs to now: hourly rows to the last hour compiled, 5-minute rows and states to the last
    5 minutes compiled. Later 5-minute sums carry on from the replay's.
    template is the YAML of the template file. on_progress is as for backtest.
    """
    from .backtest import SumStart, backtest
    from .template_sensor import load_template_sensor

    template_sensor = load_template_sensor(template, sensor)
    if derived and not template_sensor.has_sum:
        raise RewriteError(
            f"Utility meters and energy costs follow a sum, which {template_sensor.entity_id} has none of: "
            "give it a state_class of total or total_increasing"
        )
    started = now or datetime.now(timezone.utc)
    states_until = None
    if period_end is None:
        compiled = started - COMPILED_AFTER
        period_end = compiled.replace(minute=0, second=0, microsecond=0)
        states_until = datetime.fromtimestamp(compiled.timestamp() // 300 * 300, timezone.utc)
    period_start, period_end = on_the_hour("start", period_start), on_the_hour("end", period_end)
    if states_until is None:
        latest_end = started - RECORDER_MARGIN
        period_end = min(period_end, latest_end.replace(minute=0, second=0, microsecond=0))
        if period_end <= period_start:
            raise RewriteError(f"The period must end before {latest_end.isoformat()}, 15 minutes ago, on the hour")
    elif period_end <= period_start:
        raise RewriteError("The period holds no complete hour")
    row_before = _row_before(reader, template_sensor.entity_id, period_start) if template_sensor.has_sum else None
    before = row_before or {}
    result = backtest(
        reader, template, period_start, period_end,
        settings=settings, sensor=sensor, statistics_only=statistics_only,
        sum_start=SumStart(before.get("state"), before.get("sum") or 0.0), states_until=states_until,
        on_progress=on_progress,
    )
    fields = SUM_FIELDS if template_sensor.has_sum else MEASUREMENT_FIELDS
    target = _plan(
        reader, template_sensor.entity_id, period_start, period_end,
        {hour: {field: row[field] for field in fields} for hour, row in sorted(result.rows.items())},
        template_sensor.has_sum, row_before,
    )
    time_zone = ZoneInfo(reader.get_config()["time_zone"])
    plans = [target]
    refusals: dict[str, list[str]] = {}
    if reader.get_statistics_metadata(target.statistic_id)["mean_type"] == CIRCULAR_MEAN:
        refusals[target.statistic_id] = [
            f"{target.statistic_id} has a circular mean, which a replay would average as arithmetic"
        ]
    for derived_statistic in derived or []:
        if isinstance(derived_statistic, EnergyCost) and derived_statistic.price_entity:
            derived_statistic, price_refusals = _with_prices(reader, derived_statistic, target)
            if price_refusals:
                refusals[derived_statistic.statistic_id] = price_refusals
        derived_row_before = _row_before(reader, derived_statistic.statistic_id, period_start)
        plans.append(_plan(
            reader, derived_statistic.statistic_id, period_start, period_end,
            _derived_rows(derived_statistic, target, derived_row_before, time_zone), True, derived_row_before,
            target.statistic_id,
        ))
    return RewritePlan(
        statistics=plans, backtest=result,
        replayed_states=ReplayedStates(
            timeline=result.timeline, five_minute_rows=result.five_minute_rows, end=result.states_end
        ) if result.timeline else None,
        to_now=states_until is not None,
        template_sha256=hashlib.sha256(template.encode()).hexdigest(), refusals=refusals,
    )


def apply_rewrite(
    plan: RewritePlan,
    writer: HistoryWriter,
    *,
    backup: TextIO,
    log_file: Path | PendingLog,
) -> list[StatisticWrite]:
    """Refuses before anything is written, for any statistic of the plan."""
    if plan.to_now and writer.tables is None:
        raise RewriteError("A plan to now holds 5-minute rows and states too: give the recorder's database")
    for refusals in _refusals(plan, writer).values():
        raise RewriteError(" ".join(refusals))
    recent = _recent(plan, writer)
    return [
        _write(writer, statistic, backup, log_file, plan.template_sha256, recent if statistic is plan.target else None)
        for statistic in plan.statistics
    ]


def preview_rewrite(plan: RewritePlan, writer: HistoryWriter) -> list[StatisticWrite]:
    """What apply_rewrite would write or refuse."""
    refusals = _refusals(plan, writer)
    recent = _recent(plan, writer)
    return [
        _statistic_write(
            statistic, None, refusals.get(statistic.statistic_id, []), recent if statistic is plan.target else None
        )
        for statistic in plan.statistics
    ]


def _refusals(plan: RewritePlan, writer: HistoryWriter) -> dict[str, list[str]]:
    refusals = {statistic_id: list(reasons) for statistic_id, reasons in plan.refusals.items()}
    for statistic in plan.statistics:
        if refusal := writer.refusal(statistic.statistic_id):
            refusals.setdefault(statistic.statistic_id, []).append(refusal)
    return refusals


def _recent(plan: RewritePlan, writer: HistoryWriter) -> Snapshot | None:
    if writer.tables is None or plan.replayed_states is None:
        return None
    fields = SUM_FIELDS if plan.target.has_sum else MEASUREMENT_FIELDS
    return _replay_snapshot(writer.tables, plan.target.statistic_id, plan.replayed_states, fields)


def _replay_snapshot(
    tables: RecorderTables, statistic_id: str, replayed: ReplayedStates, fields: tuple[str, ...]
) -> Snapshot:
    """The replay's 5-minute rows, and a state at each change of its value, for the hours replayed from states.

    States take the attributes of the entity's latest state, and are unavailable where the replay has no number. An
    entity the recorder has never recorded a state for gets none.
    """
    start, end = replayed.timeline[0][0], replayed.end
    metadata_id = tables.statistic_metadata_id(statistic_id)
    rows = [
        new_five_minute_row(metadata_id, at, {name: row[name] for name in fields})
        for at, row in sorted(replayed.five_minute_rows.items())
    ]
    states = []
    if like := tables.latest_state(statistic_id):
        before = tables.last_state_before(statistic_id, start)
        previous = before["state"] if before else None
        for at, value in replayed.timeline:
            text = "unavailable" if value is None else repr(value)
            if text != previous:
                states.append(new_state(like, text, at))
                previous = text
    return Snapshot(statistic_id, start, end, rows, states)


def _plan(
    reader: HistoryReader,
    statistic_id: str,
    period_start: datetime,
    period_end: datetime,
    rows: dict[datetime, dict],
    has_sum: bool,
    row_before: dict | None,
    derived_from: str | None = None,
) -> StatisticPlan:
    existing_rows = {
        datetime.fromisoformat(row["start"]): row
        for row in read_statistic(reader, statistic_id, period_start, period_end)[1]
    }
    return StatisticPlan(statistic_id, period_start, period_end, rows, has_sum, existing_rows, row_before, derived_from)


def _with_prices(reader: HistoryReader, energy_cost: EnergyCost, target: StatisticPlan) -> tuple[EnergyCost, list[str]]:
    """The energy cost with its price sensor's hourly means over the period, and what --write would refuse.

    The price must be per the sensor's own unit, and every hour the new sum changes needs one: a missing hour, or
    every hour of a price entity without statistics, is priced at 0 so a dry run can report the rest.
    """
    try:
        price_metadata, price_rows = read_statistic(
            reader, energy_cost.price_entity, target.period_start, target.period_end
        )
    except UnknownStatisticError:
        refusal = (
            f"{energy_cost.price_entity} has no statistics: price from a sensor that has them, such as a template "
            "sensor with state_class measurement that mirrors it"
        )
        return replace(energy_cost, prices=dict.fromkeys(target.rows, 0.0)), [refusal]
    refusals = []
    meter_unit = reader.get_statistics_metadata(target.statistic_id)["statistics_unit_of_measurement"]
    price_unit = price_metadata["statistics_unit_of_measurement"] or ""
    if "/" not in price_unit or price_unit.rpartition("/")[2] != meter_unit:
        refusals.append(
            f"{energy_cost.price_entity} is priced in {price_unit or 'no unit'}, but {target.statistic_id} is in "
            f"{meter_unit}: the price must be per {meter_unit}, as this tool doesn't convert units"
        )
    prices = {
        datetime.fromisoformat(row["start"]): row["mean"] for row in price_rows if row.get("mean") is not None
    }
    previous_sum = (target.row_before or {}).get("sum")
    missing = []
    for hour, row in target.rows.items():
        if previous_sum is not None and row["sum"] != previous_sum and hour not in prices:
            missing.append(hour)
            prices[hour] = 0.0
        previous_sum = row["sum"]
    if missing:
        shown = ", ".join(hour.isoformat() for hour in missing[:5]) + (", ..." if len(missing) > 5 else "")
        refusals.append(
            f"{energy_cost.price_entity} has no price for {len(missing)} hour{'s' if len(missing) != 1 else ''} "
            f"of use: {shown}. Backfill its statistics first"
        )
    return replace(energy_cost, prices=prices), refusals


def _row_before(reader: HistoryReader, statistic_id: str, start: datetime) -> dict | None:
    """The last row before start: looked for in the day before, then the year before, then ever."""
    for search_start in (start - timedelta(days=1), start - timedelta(days=366), EARLIEST):
        if rows := read_statistic(reader, statistic_id, search_start, start)[1]:
            return rows[-1] | {"hour": datetime.fromisoformat(rows[-1]["start"])}
    return None


def _derived_rows(
    derived_statistic: UtilityMeter | EnergyCost, target: StatisticPlan, row_before: dict | None, time_zone: ZoneInfo
) -> dict[datetime, dict]:
    """From the statistic's row before the period, following each change in the target's new sum.

    Without the target's row before the period, the first hour's change is unknown, and counted as none.
    """
    rows = {}
    previous_hour = row_before["hour"] if row_before else None
    state = (row_before or {}).get("state") or 0.0
    total = (row_before or {}).get("sum") or 0.0
    previous_target_sum = (target.row_before or {}).get("sum")
    for hour, target_row in target.rows.items():
        sum_change = 0.0 if previous_target_sum is None else target_row["sum"] - previous_target_sum
        increment = derived_statistic.increment(sum_change, hour)
        new_cycle = previous_hour is None or derived_statistic.cycle_start(
            hour.astimezone(time_zone)
        ) != derived_statistic.cycle_start(previous_hour.astimezone(time_zone))
        state = increment if new_cycle else state + increment
        total += increment
        rows[hour] = {"state": state, "sum": total}
        previous_hour, previous_target_sum = hour, target_row["sum"]
    return rows


def _statistic_write(
    plan: StatisticPlan,
    backup_key: str | None,
    refusals: list[str],
    recent: Snapshot | None = None,
    recorder_seconds: float | None = None,
) -> StatisticWrite:
    return StatisticWrite(
        statistic_id=plan.statistic_id,
        period_end=plan.period_end,
        overwritten_hours=plan.overwritten_hours,
        new_hours=plan.new_hours,
        cleared_hours=plan.cleared_hours,
        backup_id=backup_key,
        sum_adjustment=plan.sum_adjustment,
        refusals=refusals,
        five_minute_rows=len(recent.five_minute_rows) if recent else 0,
        states=len(recent.states) if recent else 0,
        recorder_seconds=recorder_seconds,
    )


def _write(
    writer: HistoryWriter,
    plan: StatisticPlan,
    backup_stream: TextIO,
    log_file: Path | PendingLog,
    template_sha256: str,
    recent: Snapshot | None = None,
) -> StatisticWrite:
    """Backs up, logs, shifts the later sums, then replaces the period.

    Undo recovers from a failure at any step after the log entry, from the backups.
    """
    backup = export_statistic(writer, plan.statistic_id, plan.period_start, plan.period_end)
    if recent:
        # A run to now replaces 5-minute rows and states past the period's last hour, up to the snapshot's end
        backup["recorder"] = writer.tables.snapshot(
            plan.statistic_id, plan.period_start, max(plan.period_end, recent.end)
        ).to_json()
    write_backup(backup, backup_stream)
    backup_key = backup_id(backup)
    writer.require_writable(backup["metadata"])
    rows = [{"start": hour.isoformat()} | row for hour, row in sorted(plan.rows.items())]
    log_entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "action": "rewrite",
        "statistic_id": plan.statistic_id,
        "period_start": plan.period_start.isoformat(),
        "period_end": plan.period_end.isoformat(),
        "row_count": len(rows),
        "backup": backup_key,
        "template_sha256": template_sha256,
        "new_hours": [hour.isoformat() for hour in plan.new_hours],
        "cleared_hours": [hour.isoformat() for hour in plan.cleared_hours],
    }
    if plan.derived_from is not None:
        log_entry["derived_from"] = plan.derived_from
    if plan.sum_adjustment:
        log_entry["sum_adjustment"] = {
            "start_time": plan.shift_start.isoformat(), "adjustment": plan.sum_adjustment
        }
    append_to_log(log_file, log_entry)
    if plan.sum_adjustment:
        _shift_sums(
            writer, log_file, backup_key, backup["metadata"], plan.shift_start, plan.sum_adjustment
        )
    recorder_seconds = writer.replace_period(backup["metadata"], plan.period_start, plan.period_end, rows, recent)
    return _statistic_write(plan, backup_key, [], recent, recorder_seconds)


def _shift_sums(
    writer: HistoryWriter,
    log_file: Path | PendingLog,
    backup_key: str,
    metadata: dict,
    start: datetime,
    adjustment: float,
):
    """Logged before and after, so undo knows whether it was made, or that it can't tell."""
    shift = {"statistic_id": metadata["statistic_id"], "backup": backup_key, "start_time": start.isoformat(),
             "adjustment": adjustment}
    append_to_log(log_file, {"time": datetime.now(timezone.utc).isoformat(), "action": "sum_adjusting"} | shift)
    try:
        writer.shift_sums(metadata, start, adjustment)
    except HomeAssistantError:
        append_to_log(log_file, {"time": datetime.now(timezone.utc).isoformat(), "action": "sum_adjust_failed"} | shift)
        raise
    append_to_log(log_file, {"time": datetime.now(timezone.utc).isoformat(), "action": "sum_adjusted"} | shift)


class UndoError(RewriteError):
    pass


def undo(writer: HistoryWriter, backup: dict, log_file: Path | PendingLog) -> dict:
    """Undoes the rewrite or remap that made backup: shifts back the sums it shifted, then restores the backup.

    A run that wrote the recorder's database needs it to put back its 5-minute rows and states. It can be repeated to
    finish an undo that failed part way.
    """
    rewrite_entry, shifts_made = _rewrite_entry(log_file, backup)
    statistic_id = rewrite_entry["statistic_id"]
    backup_key = _backup_key(rewrite_entry)
    snapshot = backup.get("recorder")
    if snapshot is None and "recorder_backup_file" in rewrite_entry:
        # Versions before backups held their recorder snapshot kept it in a file the log entry names
        snapshot = json.loads(Path(rewrite_entry["recorder_backup_file"]).read_text())
    if snapshot is not None and writer.tables is None:
        raise UndoError(
            f"The run backed up as {backup_key} also wrote the recorder's 5-minute rows and states: "
            "give the recorder's database to put them back"
        )
    if refusal := writer.refusal(statistic_id):
        raise UndoError(refusal)
    log_entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "action": "undo",
        "statistic_id": statistic_id,
        "backup": backup_key,
        "period_start": backup["period_start"],
        "period_end": backup["period_end"],
        "restored_row_count": len(backup["rows"]),
    }
    append_to_log(log_file, log_entry)
    if shifted := sum(shift["adjustment"] for shift in shifts_made):
        _shift_sums(
            writer, log_file, backup_key, backup["metadata"], datetime.fromisoformat(shifts_made[0]["start_time"]),
            -shifted,
        )
    first_format = snapshot is not None and is_first_format(snapshot)
    recent = Snapshot.from_json(snapshot) if snapshot is not None and not first_format else None
    if rewrite_entry["action"] == "remap":
        # A remap keeps the backup's hours, so writing them puts them back without clearing the 5-minute rows
        writer.write_hours(backup["metadata"], backup["rows"])
        if recent is not None:
            period_end = datetime.fromisoformat(backup["period_end"])
            # After a period with an end, _shift_sums has shifted the later sums back already
            hours_from = period_end if recent.end > period_end else None
            # A remap adds no rows, so any after the backup's last were compiled since
            writer.tables.replace(recent, hours_from, rows_end=recent.last_row_end)
    else:
        replace_from_backup(writer, backup, recent)
    if first_format:
        restore_first_format(writer.tables, snapshot)
    return log_entry


def _backup_key(entry: dict) -> str:
    """The backup a log entry names: its backup_id, or the file it was saved to by versions before backup_id."""
    return entry.get("backup") or entry["backup_file"]


def _names(entry: dict, backup: dict) -> bool:
    return _backup_key(entry) == backup_id(backup) or Path(_backup_key(entry)).name == legacy_backup_name(backup)


def run_of(entries: list[dict], backup: dict) -> tuple[str | None, bool]:
    """Whether a rewrite or a remap made backup, by the log's entries, and whether it has been undone since."""
    action, undone = None, False
    for entry in entries:
        if entry["action"] in ("rewrite", "remap", "undo") and _names(entry, backup):
            action, undone = (action, True) if entry["action"] == "undo" else (entry["action"], False)
    return action, undone


def _rewrite_entry(log_file: Path | PendingLog, backup: dict) -> tuple[dict, list[dict]]:
    """The rewrite that made backup, and the sum shifts made for it, by it and by any undo of it.

    Refuses if a later rewrite of the statistic still stands, as undoing this one first would undo some of that one
    too, or if a shift was started but the log doesn't say whether it was made.
    """
    entries = read_log(log_file)
    log_name = log_file.path if isinstance(log_file, PendingLog) else log_file
    for index, entry in enumerate(entries):
        if entry["action"] in ("rewrite", "remap") and _names(entry, backup):
            break
    else:
        raise UndoError(f"{log_name} has no rewrite or remap backed up as {backup_id(backup)}")
    backup_key = _backup_key(entry)
    later = entries[index + 1:]
    undone = {_backup_key(later_entry) for later_entry in later if later_entry["action"] == "undo"}
    if standing := [
        _backup_key(later_entry)
        for later_entry in later
        if later_entry["action"] in ("rewrite", "remap")
        and later_entry["statistic_id"] == entry["statistic_id"]
        and _backup_key(later_entry) not in undone
    ]:
        raise UndoError(
            f"{entry['statistic_id']} was rewritten again after {backup_key}: undo {', '.join(standing)} first"
        )
    shift_entries = [
        later_entry for later_entry in later
        if later_entry["action"].startswith("sum_adjust") and _backup_key(later_entry) == backup_key
    ]
    started = sum(shift["action"] == "sum_adjusting" for shift in shift_entries)
    finished = sum(shift["action"] in ("sum_adjusted", "sum_adjust_failed") for shift in shift_entries)
    if started != finished:
        raise UndoError(
            f"{log_name} has a sum_adjusting entry for {backup_key} with no sum_adjusted or sum_adjust_failed "
            f"after it, so whether {entry['statistic_id']}'s later sums were shifted is unknown: compare them with "
            "the backup, and log the outcome before undoing"
        )
    return entry, [shift for shift in shift_entries if shift["action"] == "sum_adjusted"]
