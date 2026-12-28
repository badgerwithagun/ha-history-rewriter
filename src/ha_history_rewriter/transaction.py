"""Everything a run writes, in one transaction on the recorder's SQLite database.

It stands in for the command line's client, and for its RecorderDatabase, so both write by the same steps. It must run
where the recorder can't compile or record meanwhile: on the recorder's own thread.
"""

import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .backup import UnsupportedStatisticError
from .reader import UnknownStatisticError
from .recorder import FIVE_MINUTES, HOUR, RecorderDatabase

LOCK_TIMEOUT = 10
"""Seconds to wait for another program's write to the database, which holds up the recorder."""
ROW_COLUMNS = ("mean", "mean_weight", "min", "max", "state", "sum")


class RecorderTransaction(RecorderDatabase):
    """Commits at the end of its with block, or changes nothing if that fails. Outside one, it only reads."""

    recorder_waits = True
    names_unnamed_statistics = False

    def __init__(self, path: Path, ha_version: str):
        super().__init__(path, LOCK_TIMEOUT)
        self.ha_version = ha_version
        self.written_metadata_ids: set[int] = set()
        # The log says a run was committed, so the commit must survive a power cut
        self.connection.execute("pragma synchronous = full")

    def __enter__(self):
        self.connection.execute("begin immediate")
        return self

    def __exit__(self, error_type, error, traceback):
        try:
            if error_type is None:
                self.connection.commit()
            else:
                self.connection.rollback()
        finally:
            self.connection.close()

    def wait_until_cleared(self, *_):
        """Its clears are made at once, and waiting would hold the recorder up."""

    @contextmanager
    def _transaction(self):
        """Part of the one the with block began."""
        yield

    def get_statistics_metadata(self, statistic_id: str) -> dict:
        row = self.connection.execute("select * from statistics_meta where statistic_id = ?", (statistic_id,)).fetchone()
        if row is None:
            raise UnknownStatisticError(f"No statistics found for {statistic_id}")
        return {
            "statistic_id": statistic_id,
            "source": row["source"],
            "name": row["name"],
            "statistics_unit_of_measurement": row["unit_of_measurement"],
            "unit_class": row["unit_class"],
            "mean_type": row["mean_type"],
            "has_sum": bool(row["has_sum"]),
        }

    def statistics_during_period(
        self, statistic_id: str, start: datetime, end: datetime, units: dict[str, str] | None = None
    ) -> list[dict]:
        """Always in the statistic's own unit."""
        rows = self.connection.execute(
            "select * from statistics where metadata_id = ? and start_ts >= ? and start_ts < ? order by start_ts",
            (self.statistic_metadata_id(statistic_id), start.timestamp(), end.timestamp()),
        )
        return [
            {column: row[column] for column in ROW_COLUMNS}
            | {"start": row["start_ts"] * 1000,
               "last_reset": None if row["last_reset_ts"] is None else row["last_reset_ts"] * 1000}
            for row in rows
        ]

    def require_importable(self, metadata: dict):
        """Circular means included, but only as the statistic is now: its unit and kind aren't written."""
        current = self.get_statistics_metadata(metadata["statistic_id"])
        for name, now, backed_up in (
            ("unit", current["statistics_unit_of_measurement"], metadata["unit_of_measurement"]),
            ("mean_type", current["mean_type"], metadata["mean_type"]),
            ("has_sum", current["has_sum"], metadata["has_sum"]),
        ):
            if now != backed_up:
                raise UnsupportedStatisticError(
                    f"{metadata['statistic_id']} has a {name} of {now} now, and the backup has {backed_up}: "
                    "its values can't be put back as they are"
                )

    def import_statistics(self, metadata: dict, rows: list[dict]):
        self.require_importable(metadata)
        metadata_id = self._written(metadata["statistic_id"])
        self.connection.executemany(
            """insert into statistics
                   (metadata_id, start_ts, created_ts, last_reset_ts, mean, mean_weight, min, max, state, sum)
               values (:metadata_id, :start_ts, :created_ts, :last_reset_ts,
                       :mean, :mean_weight, :min, :max, :state, :sum)
               on conflict (metadata_id, start_ts) do update set
                   last_reset_ts = excluded.last_reset_ts, mean = excluded.mean, mean_weight = excluded.mean_weight,
                   min = excluded.min, max = excluded.max, state = excluded.state, sum = excluded.sum""",
            [
                {column: row.get(column) for column in ROW_COLUMNS}
                | {"metadata_id": metadata_id, "start_ts": _timestamp(row["start"]), "created_ts": time.time(),
                   "last_reset_ts": _timestamp(row.get("last_reset"))}
                for row in rows
            ],
        )

    def adjust_sum_statistics(self, statistic_id: str, start: datetime, adjustment: float, unit: str | None):
        for table in ("statistics", "statistics_short_term"):
            self.connection.execute(
                f"update {table} set sum = sum + ? where metadata_id = ? and start_ts >= ?",
                (adjustment, self._written(statistic_id), start.timestamp()),
            )

    def clear_statistics(self, statistic_id: str, start: datetime, end: datetime):
        """Every row overlapping the range, as Home Assistant's own does."""
        for table, duration in (("statistics", HOUR), ("statistics_short_term", FIVE_MINUTES)):
            self.connection.execute(
                f"delete from {table} where metadata_id = ? and start_ts > ? and start_ts < ?",
                (self._written(statistic_id), start.timestamp() - duration, end.timestamp()),
            )

    def _written(self, statistic_id: str) -> int:
        metadata_id = self.statistic_metadata_id(statistic_id)
        self.written_metadata_ids.add(metadata_id)
        return metadata_id


def _timestamp(text: str | None) -> float | None:
    return None if text is None else datetime.fromisoformat(text).timestamp()
