"""Restates a statistic through a table of old to new values, with the sums that count its changes.

For a change of formula that turns each old value into one new value, such as a new calibration. Rows are mapped
in place, so corrections already in the old values carry over. With the recorder's database, the statistic's
5-minute rows and its entity's recorded states are restated too.
"""

from __future__ import annotations

import bisect
import math
import csv
import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from .backup import _spook_metadata, _spook_row, backup_id, export_statistic, read_statistic, write_backup
from .reader import HistoryReader
from .recorder import RecorderDatabase
from .rewrite import BATCH_SIZE, RECORDER_MARGIN, RewriteError, _append, _row_before, _shift_sums

if TYPE_CHECKING:
    from .client import HomeAssistantClient

FIVE_MINUTES = 300
COMPILE_DELAY = 20
"""Seconds after each 5-minute boundary by which the recorder has compiled the period that just ended."""
WRITE_WINDOW = 150
"""Seconds after that in which a run to now must write the recorder: well before the next compile."""


class RemapError(RewriteError):
    pass


@dataclass(frozen=True)
class Table:
    """Old values and the new value for each, joined by straight lines. Values outside it take its end values."""

    old: tuple[float, ...]
    new: tuple[float, ...]

    def __post_init__(self):
        if len(self.old) < 2 or len(self.old) != len(self.new):
            raise RemapError("A table needs at least two points, each an old value and a new one")
        if any(later <= earlier for earlier, later in zip(self.old, self.old[1:])):
            raise RemapError("A table's old values must increase from one point to the next")

    @classmethod
    def parse(cls, text: str) -> "Table":
        """CSV of old,new per line; a header line and lines starting with # are skipped."""
        points = []
        for line_number, row in enumerate(csv.reader(text.splitlines()), 1):
            if not row or row[0].lstrip().startswith("#"):
                continue
            try:
                points.append((float(row[0]), float(row[1])))
            except (ValueError, IndexError):
                if points:
                    raise RemapError(f"The table's line {line_number}: expected old,new, not {','.join(row)!r}")
        return cls(tuple(old for old, _ in points), tuple(new for _, new in points))

    def __call__(self, value: float) -> float:
        if value <= self.old[0]:
            return self.new[0]
        if value >= self.old[-1]:
            return self.new[-1]
        i = bisect.bisect_right(self.old, value)
        fraction = (value - self.old[i - 1]) / (self.old[i] - self.old[i - 1])
        return self.new[i - 1] + fraction * (self.new[i] - self.new[i - 1])

    def outside(self, value: float) -> bool:
        return not self.old[0] <= value <= self.old[-1]

    def scale(self, low: float, high: float) -> float:
        """New change per old change between low and high: the slope there, if they're the same value.

        Values a rounding error apart count as the same: dividing by their difference gives a slope that's noise.
        """
        if high > low and not math.isclose(low, high, rel_tol=1e-9, abs_tol=1e-9):
            return (self(high) - self(low)) / (high - low)
        if self.outside(low):
            return 0.0
        i = min(max(bisect.bisect_right(self.old, low), 1), len(self.old) - 1)
        return (self.new[i] - self.new[i - 1]) / (self.old[i] - self.old[i - 1])


@dataclass(frozen=True, kw_only=True)
class RemapWrite:
    statistic_id: str
    hours: int
    five_minute_rows: int
    states: int
    outside_table: int
    """Values outside the table, held at its end values."""
    sum_change: float | None
    """New last sum less old, for a sum: what later rows are shifted by."""
    backup_id: str | None
    """Names the backup in the log; None in a dry run."""


@dataclass(frozen=True, kw_only=True)
class RemapResult:
    hourly_end: datetime
    """Hourly rows are restated up to here; 5-minute rows and states up to cutoff."""
    cutoff: datetime
    writes: list[RemapWrite]
    recorder_seconds: float | None
    """How long the recorder's database was locked for the write."""


@dataclass(frozen=True, kw_only=True)
class RemappedStatistic:
    statistic_id: str
    rows: list[dict]
    """Its hourly rows, restated."""
    five_minute_rows: list[dict]
    states: list[dict]
    outside_table: int
    sum_change: float | None

    def outcome(self, backup_id: str | None) -> RemapWrite:
        return RemapWrite(
            statistic_id=self.statistic_id, hours=len(self.rows), five_minute_rows=len(self.five_minute_rows),
            states=len(self.states), outside_table=self.outside_table, sum_change=self.sum_change,
            backup_id=backup_id,
        )


@dataclass(frozen=True, kw_only=True)
class RemapPlan:
    """What a remap would write: plain data, so it can be made in one process and applied in another."""

    statistics: list[RemappedStatistic]
    """The measurement's, then each sum's."""
    period_start: datetime
    hourly_end: datetime
    cutoff: datetime
    to_now: bool
    planned_at: datetime
    table_sha256: str


def remap(
    client: HomeAssistantClient,
    table: str,
    statistic_id: str,
    period_start: datetime,
    period_end: datetime | None = None,
    *,
    sums: list[str] | None = None,
    recorder: Path | None = None,
    write: bool = False,
    backup: TextIO | None = None,
    log_file: Path | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    batch_size: int = BATCH_SIZE,
) -> RemapResult:
    """Plans a remap and, with write, applies it.

    With no period_end the period runs to now, which needs the recorder's database: run it just after a 5-minute
    compile, then change the formula at once, so every compile after holds only new values.

    A write needs backup, which each statistic's backup is written to before anything is changed, and log_file,
    which undo reads.
    """
    if write and (backup is None or log_file is None):
        raise RemapError("A write needs a backup and a log file")
    now = clock()
    if write and period_end is None and recorder is not None:
        _require_write_window(now)
    database = RecorderDatabase(recorder) if recorder is not None else None
    plan = plan_remap(client, table, statistic_id, period_start, period_end, sums=sums, database=database, now=now)
    if write:
        return apply_remap(
            plan, client, backup=backup, log_file=log_file, database=database, clock=clock, batch_size=batch_size
        )
    return RemapResult(
        hourly_end=plan.hourly_end, cutoff=plan.cutoff,
        writes=[statistic.outcome(None) for statistic in plan.statistics], recorder_seconds=None,
    )


def plan_remap(
    reader: HistoryReader,
    table: str,
    statistic_id: str,
    period_start: datetime,
    period_end: datetime | None = None,
    *,
    sums: list[str] | None = None,
    database: RecorderDatabase | None = None,
    now: datetime | None = None,
) -> RemapPlan:
    """Maps the statistic's mean, min and max through the table, and scales each change in the sums.

    A sum's change in an hour is scaled by the table's slope across the statistic's min and max that hour, so a sum
    counting the statistic's falls (or rises) counts them as the new values would. Later sums carry on from the new.

    With no period_end the period runs to now, which needs the recorder's database. table is the CSV of the table.
    """
    table_text, table = table, Table.parse(table)
    sums = sums or []
    now = now or datetime.now(timezone.utc)
    if period_start != period_start.replace(minute=0, second=0, microsecond=0):
        raise RemapError(f"The period's start must be on the hour, as statistics are hourly, not {period_start}")
    if period_end is None:
        if database is None:
            raise RemapError("A period to now restates 5-minute rows and states too: give --recorder-db, or an end")
        cutoff, hourly_end = now, now.replace(minute=0, second=0, microsecond=0)
    else:
        if period_end != period_end.replace(minute=0, second=0, microsecond=0):
            raise RemapError(f"The period's end must be on the hour, or left out to mean now, not {period_end}")
        latest = (now - RECORDER_MARGIN).replace(minute=0, second=0, microsecond=0)
        if period_end > latest:
            raise RemapError(f"The period must end by {latest.isoformat()}, or be left out to run to now")
        cutoff = hourly_end = period_end
    if hourly_end <= period_start:
        raise RemapError("The period holds no complete hour")
    for sum_id in sums:
        if not reader.get_statistics_metadata(sum_id)["has_sum"]:
            raise RemapError(f"{sum_id} has no sum: --sum takes a total or total_increasing statistic")
    if reader.get_statistics_metadata(statistic_id)["mean_type"] == 0:
        raise RemapError(f"{statistic_id} has no mean: remap a measurement, and give its totals with --sum")

    level_rows = read_statistic(reader, statistic_id, period_start, hourly_end)[1]
    outside = {statistic_id: 0}
    new_rows = {statistic_id: []}
    level_hours = {}
    for row in level_rows:
        if row.get("mean") is None:
            continue
        hour = datetime.fromisoformat(row["start"])
        values = {field: row[field] for field in ("mean", "min", "max") if row.get(field) is not None}
        level_hours[hour.timestamp()] = values
        outside[statistic_id] += sum(table.outside(value) for value in values.values())
        new_rows[statistic_id].append(row | {field: table(value) for field, value in values.items()})
    level_starts = sorted(level_hours)

    def hour_scale(start: float) -> float:
        """The slope across the hour's min and max; in an hour without a row, at the nearest earlier mean."""
        if values := level_hours.get(start):
            return table.scale(values.get("min", values["mean"]), values.get("max", values["mean"]))
        i = bisect.bisect_left(level_starts, start)
        nearest = level_hours[level_starts[i - 1] if i else level_starts[0]]["mean"] if level_starts else None
        return 1.0 if nearest is None else table.scale(nearest, nearest)

    adjustments: dict[str, dict[float, float]] = {}
    old_hourly_sums: dict[str, dict[float, float]] = {}
    for sum_id in sums:
        before = _row_before(reader, sum_id, period_start)
        previous = before.get("sum") if before else None
        adjustment, by_hour, old_by_hour, rows = 0.0, {}, {}, []
        for row in read_statistic(reader, sum_id, period_start, hourly_end)[1]:
            start = datetime.fromisoformat(row["start"]).timestamp()
            if row.get("sum") is None:
                continue
            if previous is not None:
                adjustment += (row["sum"] - previous) * (hour_scale(start) - 1)
            previous = row["sum"]
            by_hour[start], old_by_hour[start] = adjustment, row["sum"]
            rows.append(row | {"sum": row["sum"] + adjustment})
        new_rows[sum_id], adjustments[sum_id], old_hourly_sums[sum_id] = rows, by_hour, old_by_hour
        outside[sum_id] = 0

    recorder_updates: dict[str, tuple[list, list, dict]] = {}
    if database is not None:
        recorder_updates = _recorder_updates(
            database, table, statistic_id, sums, period_start, cutoff, hourly_end, hour_scale, adjustments,
            old_hourly_sums, outside,
        )
    sum_changes = {sum_id: (rows[-1]["sum"] - old_hourly_sums[sum_id][max(old_hourly_sums[sum_id])] if rows else 0.0)
                   for sum_id, rows in new_rows.items() if sum_id in sums}
    for sum_id in sums:
        if sum_id in recorder_updates and recorder_updates[sum_id][2].get("final") is not None:
            sum_changes[sum_id] = recorder_updates[sum_id][2]["final"]
    if period_end is None:
        for sum_id in sums:
            if later := reader.statistics_during_period(sum_id, hourly_end, hourly_end + timedelta(days=3650)):
                raise RemapError(f"{sum_id} has hourly rows from {later[0]['start']}, after the period to now")

    statistics = []
    for remapped_id in [statistic_id, *sums]:
        states, five_minute_rows, _ = recorder_updates.get(remapped_id, ([], [], {}))
        statistics.append(RemappedStatistic(
            statistic_id=remapped_id, rows=new_rows[remapped_id], five_minute_rows=five_minute_rows, states=states,
            outside_table=outside[remapped_id], sum_change=sum_changes.get(remapped_id),
        ))
    return RemapPlan(
        statistics=statistics, period_start=period_start, hourly_end=hourly_end, cutoff=cutoff,
        to_now=period_end is None, planned_at=now, table_sha256=hashlib.sha256(table_text.encode()).hexdigest(),
    )


def apply_remap(
    plan: RemapPlan,
    client: HomeAssistantClient,
    *,
    backup: TextIO,
    log_file: Path,
    database: RecorderDatabase | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    batch_size: int = BATCH_SIZE,
) -> RemapResult:
    """Writes the plan through Home Assistant's API, and the recorder's database, which a plan made with it needs."""
    if database is None and any(statistic.five_minute_rows or statistic.states for statistic in plan.statistics):
        raise RemapError("The plan holds 5-minute rows and states too: give the recorder's database")
    if plan.to_now:
        _require_write_window(clock(), started_at=plan.planned_at)
    measurement_id = plan.statistics[0].statistic_id
    writes, backups = [], {}
    for statistic in plan.statistics:
        saved = export_statistic(client, statistic.statistic_id, plan.period_start, plan.hourly_end)
        if database is not None:
            saved["recorder"] = database.snapshot(statistic.statistic_id, plan.period_start, plan.cutoff).to_json()
        write_backup(saved, backup)
        backups[statistic.statistic_id] = saved
        entry = {
            "time": datetime.now(timezone.utc).isoformat(), "action": "remap", "statistic_id": statistic.statistic_id,
            "period_start": plan.period_start.isoformat(), "period_end": plan.hourly_end.isoformat(),
            "cutoff": plan.cutoff.isoformat(), "row_count": len(statistic.rows), "backup": backup_id(saved),
            "table_sha256": plan.table_sha256,
        }
        if statistic.statistic_id != measurement_id:
            entry["derived_from"] = measurement_id
        _append(log_file, entry)
        writes.append(statistic.outcome(backup_id(saved)))

    recorder_seconds = None
    if database is not None:
        if plan.to_now:
            _require_write_window(clock(), started_at=plan.planned_at)
        recorder_seconds = database.update(
            [state for statistic in plan.statistics for state in statistic.states],
            [row for statistic in plan.statistics for row in statistic.five_minute_rows],
        )
    if not plan.to_now:
        for statistic in plan.statistics:
            if statistic.sum_change:
                saved = backups[statistic.statistic_id]
                _shift_sums(
                    client, log_file, backup_id(saved), statistic.statistic_id, plan.hourly_end,
                    statistic.sum_change, saved["metadata"]["unit_of_measurement"],
                )
    for statistic in plan.statistics:
        metadata = _spook_metadata(backups[statistic.statistic_id])
        rows = [_spook_row(row) for row in statistic.rows]
        for batch_start in range(0, len(rows), batch_size):
            client.import_statistics(metadata, rows[batch_start:batch_start + batch_size])
    return RemapResult(
        hourly_end=plan.hourly_end, cutoff=plan.cutoff, writes=writes, recorder_seconds=recorder_seconds
    )


def _recorder_updates(database, table, statistic_id, sums, period_start, cutoff, hourly_end, hour_scale, adjustments,
                      old_hourly_sums, outside) -> dict[str, tuple[list, list, dict]]:
    """Per statistic: state updates, 5-minute row updates, and what they replace plus the sum's final change.

    5-minute rows in a restated hour scale by the hour's slope, so the hour's last row meets its hourly row; rows
    after the last restated hour use their own 5-minute min and max.
    """
    updates = {}
    level_five_minutes = {}
    rows, states = [], []
    backup = {"states": [], "five_minute_rows": []}
    for row in database.five_minute_rows(statistic_id, period_start, cutoff):
        start, mean, low, high = row["start_ts"], row["mean"], row["min"], row["max"]
        if mean is None or start + FIVE_MINUTES > cutoff.timestamp():
            continue
        level_five_minutes[start] = (low if low is not None else mean, high if high is not None else mean)
        outside[statistic_id] += sum(table.outside(v) for v in (mean, low, high) if v is not None)
        rows.append(row | {name: table(row[name]) for name in ("mean", "min", "max") if row[name] is not None})
        backup["five_minute_rows"].append(row)
    for state in database.states(statistic_id, period_start, cutoff):
        try:
            value = float(state["state"])
        except (TypeError, ValueError):
            continue
        states.append(state | {"state": repr(table(value))})
        backup["states"].append(state)
    updates[statistic_id] = (states, rows, {"backup": backup})

    for sum_id in sums:
        rows, backup = [], {"states": [], "five_minute_rows": []}
        hours = sorted(adjustments[sum_id])
        running, current_hour, previous = 0.0, None, None
        for row in database.five_minute_rows(sum_id, period_start, cutoff):
            start, total = row["start_ts"], row["sum"]
            if total is None or start + FIVE_MINUTES > cutoff.timestamp():
                continue
            hour = start // 3600 * 3600
            if hour != current_hour:
                i = bisect.bisect_left(hours, hour)
                if i:
                    running, previous = adjustments[sum_id][hours[i - 1]], old_hourly_sums[sum_id][hours[i - 1]]
                current_hour = hour
            if previous is not None:
                if hour < hourly_end.timestamp():
                    scale = hour_scale(hour)
                elif start in level_five_minutes:
                    scale = table.scale(*level_five_minutes[start])
                else:
                    scale = hour_scale(hour)
                running += (total - previous) * (scale - 1)
            previous = total
            rows.append(row | {"sum": total + running})
            backup["five_minute_rows"].append(row)
        updates[sum_id] = ([], rows, {"backup": backup, "final": running if rows else None})
    return updates


def _require_write_window(now: datetime, started_at: datetime | None = None):
    """Refuses unless now is after the last 5-minute compile and well before the next, and in the same window."""
    since_boundary = now.timestamp() % FIVE_MINUTES
    same_window = started_at is None or now.timestamp() // FIVE_MINUTES == started_at.timestamp() // FIVE_MINUTES
    if not (COMPILE_DELAY <= since_boundary <= COMPILE_DELAY + WRITE_WINDOW and same_window):
        raise RemapError(
            f"A period to now must be written between {COMPILE_DELAY} and {COMPILE_DELAY + WRITE_WINDOW} seconds "
            f"after a 5-minute boundary, between the recorder's compiles: it's {since_boundary:.0f}"
        )


def seconds_until_write_window(now: datetime, needed: float = 60) -> float:
    """How long to wait for a write window with at least needed seconds left in it."""
    since_boundary = now.timestamp() % FIVE_MINUTES
    if COMPILE_DELAY <= since_boundary <= COMPILE_DELAY + WRITE_WINDOW - needed:
        return 0.0
    return (COMPILE_DELAY - since_boundary) % FIVE_MINUTES
