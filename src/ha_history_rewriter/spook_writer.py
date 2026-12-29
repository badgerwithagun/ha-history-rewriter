"""The command line's writer: hourly rows go through Spook and Home Assistant's WebSocket API, which import and clear
in the background, and the rest straight into the recorder's database, if it is given.
"""

import time
from datetime import datetime, timedelta
from pathlib import Path

from .backup import CIRCULAR_MEAN, UnsupportedStatisticError
from .client import HomeAssistantClient
from .recorder import FIVE_MINUTES, RecorderError, RecorderTables, Snapshot, first_whole_hour
from .recorder_database import RecorderDatabase
from .rewrite import COMPILED_AFTER, RewriteError

BATCH_SIZE = 1000
"""Rows per import call: about 100 kB, well inside the 4 MB a Home Assistant WebSocket message may be."""
CLEAR_RANGE_VERSION = (2026, 12)
"""The first Home Assistant release checked to clear only a range of a statistic's rows: older ones clear it all."""
CLEAR_TIMEOUT = 60
"""Seconds to wait for the recorder to carry out a clear Home Assistant has queued."""
HOUR_LEFT = timedelta(minutes=10)
"""A run to now writes only with this much of the hour left, so the recorder doesn't compile the hour meanwhile."""
COMPILE_SECONDS = int(COMPILED_AFTER.total_seconds())
WRITE_WINDOW = 150
"""Seconds after a compile is done in which a remap to now must write the recorder: well before the next one."""


class SpookWriter:
    adds_and_deletes_statistics = False
    """Spook can't set a statistic's metadata as a backup has it, nor the recorder's ID of its 5-minute rows."""

    def __init__(self, client: HomeAssistantClient, recorder: Path | None = None, batch_size: int = BATCH_SIZE):
        self._client = client
        self._batch_size = batch_size
        self.tables = RecorderDatabase(recorder) if recorder is not None else None
        self.ha_version = client.ha_version
        self.get_statistics_metadata = client.get_statistics_metadata
        self.statistics_during_period = client.statistics_during_period

    def refusal(self, statistic_id: str) -> str | None:
        year, month = (int(part) for part in self.ha_version.split(".")[:2])
        if (year, month) >= CLEAR_RANGE_VERSION:
            return None
        return (
            f"{statistic_id}: replacing a period of statistics needs Home Assistant "
            f"{'.'.join(map(str, CLEAR_RANGE_VERSION))} or later to clear it, but this is {self.ha_version}"
        )

    def require_writable(self, metadata: dict):
        if metadata["mean_type"] == CIRCULAR_MEAN:
            raise UnsupportedStatisticError(
                f"{metadata['statistic_id']} has a circular mean, which Spook would import as arithmetic"
            )

    def replace_period(
        self, metadata: dict, start: datetime, end: datetime, rows: list[dict], recent: Snapshot | None = None
    ) -> float | None:
        self.require_writable(metadata)
        self._client.clear_statistics(metadata["statistic_id"], first_whole_hour(start), end)
        self.write_hours(metadata, rows)
        if recent is None:
            return None
        # Only whole hours are cleared: replace deletes the rows before them itself
        wait_until_cleared(self.tables, metadata["statistic_id"], first_whole_hour(start), end)
        return self.tables.replace(recent, hours_from=end)

    def write_hours(self, metadata: dict, rows: list[dict]):
        self.require_writable(metadata)
        for first in range(0, len(rows), self._batch_size):
            self._client.import_statistics(_spook_metadata(metadata), [
                _spook_row(row) for row in rows[first:first + self._batch_size]
            ])

    def shift_sums(self, metadata: dict, start: datetime, adjustment: float):
        self._client.adjust_sum_statistics(
            metadata["statistic_id"], start, adjustment, metadata["unit_of_measurement"]
        )

    def stored_name(self, metadata: dict) -> str:
        return metadata["name"] or metadata["statistic_id"]

    def add_statistic(self, metadata: dict, metadata_id: int | None = None) -> int:
        raise UnsupportedStatisticError(f"{metadata['statistic_id']}: see adds_and_deletes_statistics")

    def delete_statistic(self, statistic_id: str):
        raise UnsupportedStatisticError(f"{statistic_id}: see adds_and_deletes_statistics")

    def holds_rows(self, statistic_id: str) -> bool:
        raise UnsupportedStatisticError(f"{statistic_id}: see adds_and_deletes_statistics")


def wait_until_cleared(
    tables: RecorderTables, statistic_id: str, start: datetime, end: datetime, timeout: float = CLEAR_TIMEOUT
):
    """Home Assistant queues a clear and answers before the recorder has made it: rows written sooner are lost."""
    deadline = time.monotonic() + timeout
    while tables.five_minute_rows(statistic_id, start, end):
        if time.monotonic() > deadline:
            raise RecorderError(
                f"The recorder hadn't cleared {statistic_id}'s 5-minute rows from {start.isoformat()} after "
                f"{timeout} seconds, so they weren't written"
            )
        time.sleep(0.5)


def require_hour_left(hour: datetime, now: datetime):
    if now >= hour + timedelta(hours=1) - HOUR_LEFT:
        raise RewriteError(
            f"The recorder compiles the hour from {hour.isoformat()} at its end, less than "
            f"{HOUR_LEFT.total_seconds() / 60:.0f} minutes away, and a run to now must write before then: "
            f"run it again after {(hour + timedelta(hours=1) + COMPILED_AFTER).isoformat()}"
        )


def require_write_window(now: datetime, started_at: datetime | None = None):
    """Refuses unless now is after the last 5-minute compile and well before the next, and in the same window."""
    since_boundary = now.timestamp() % FIVE_MINUTES
    same_window = started_at is None or now.timestamp() // FIVE_MINUTES == started_at.timestamp() // FIVE_MINUTES
    if not (COMPILE_SECONDS <= since_boundary <= COMPILE_SECONDS + WRITE_WINDOW and same_window):
        raise RewriteError(
            f"A period to now must be written between {COMPILE_SECONDS} and {COMPILE_SECONDS + WRITE_WINDOW} seconds "
            f"after a 5-minute boundary, between the recorder's compiles: it's {since_boundary:.0f}"
        )


def seconds_until_write_window(now: datetime, needed: float = 60) -> float:
    """How long to wait for a write window with at least needed seconds left in it."""
    since_boundary = now.timestamp() % FIVE_MINUTES
    if COMPILE_SECONDS <= since_boundary <= COMPILE_SECONDS + WRITE_WINDOW - needed:
        return 0.0
    return (COMPILE_SECONDS - since_boundary) % FIVE_MINUTES


def _spook_metadata(metadata: dict) -> dict:
    """Spook takes has_mean, not mean_type, and imports has_mean as an arithmetic mean.

    unit_class is left out, as it was before backups held it.
    """
    return {name: value for name, value in metadata.items() if name not in ("mean_type", "unit_class")} | {
        "has_mean": metadata["mean_type"] != 0
    }


def _spook_row(row: dict) -> dict:
    """Spook rejects null for every field except last_reset; leaving them out means the same."""
    return {field: value for field, value in row.items() if value is not None}
