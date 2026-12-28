"""The command line's rewrite and remap: each plans a run and, for a write, applies it through SpookWriter."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from .client import HomeAssistantClient
from .remap import RemapError, RemapResult, apply_remap, plan_remap, preview_remap
from .rewrite import (
    EnergyCost, RewriteError, StatisticWrite, UtilityMeter, apply_rewrite, plan_rewrite, preview_rewrite,
)
from .spook_writer import BATCH_SIZE, SpookWriter, require_hour_left, require_write_window

if TYPE_CHECKING:
    # A replay needs the homeassistant package and PyYAML; a remap doesn't
    from .backtest import BacktestResult
    from .settings import SettingsSection


@dataclass(frozen=True, kw_only=True)
class RewriteResult(StatisticWrite):
    backtest: BacktestResult
    derived: list[StatisticWrite]


def rewrite(
    client: HomeAssistantClient,
    template: str,
    period_start: datetime,
    period_end: datetime | None,
    *,
    backup: TextIO | None = None,
    log_file: Path | None = None,
    write: bool = False,
    settings: list[SettingsSection] | None = None,
    sensor: str | None = None,
    statistics_only: bool = False,
    derived: list[UtilityMeter | EnergyCost] | None = None,
    recorder: Path | None = None,
    now: datetime | None = None,
    batch_size: int = BATCH_SIZE,
) -> RewriteResult:
    """Plans a rewrite and, with write, applies it.

    With the recorder's database, the hours replayed from states end up holding the replay's 5-minute rows and
    states. A period_end of None needs it. A write needs backup, which each statistic's backup is written to before
    it is changed, and log_file, which undo reads.
    """
    if write and (backup is None or log_file is None):
        raise RewriteError("A write needs a backup and a log file")
    if period_end is None and recorder is None:
        raise RewriteError("A period to now restates 5-minute rows and states too: give the recorder's database")
    plan = plan_rewrite(
        client, template, period_start, period_end,
        settings=settings, sensor=sensor, statistics_only=statistics_only, derived=derived, now=now,
    )
    writer = SpookWriter(client, recorder, batch_size)
    if write:
        if plan.to_now:
            # The replay may have taken minutes: the hour must not be compiled while the writes are made
            require_hour_left(plan.target.period_end, now or datetime.now(timezone.utc))
        writes = apply_rewrite(plan, writer, backup=backup, log_file=log_file)
    else:
        writes = preview_rewrite(plan, writer)
    return RewriteResult(**vars(writes[0]), backtest=plan.backtest, derived=writes[1:])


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

    def require_between_compiles():
        if period_end is None and recorder is not None:
            require_write_window(clock(), started_at=now)

    if write:
        require_between_compiles()
    writer = SpookWriter(client, recorder, batch_size)
    plan = plan_remap(client, table, statistic_id, period_start, period_end, sums=sums, tables=writer.tables, now=now)
    if not write:
        return preview_remap(plan)
    require_between_compiles()
    return apply_remap(plan, writer, backup=backup, log_file=log_file, before_writing=require_between_compiles)
