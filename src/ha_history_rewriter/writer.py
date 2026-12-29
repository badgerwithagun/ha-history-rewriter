"""What applying a plan, a restore or an undo needs of whatever writes history: each front end has its own writer."""

from datetime import datetime
from typing import Protocol

from .recorder import RecorderTables, Snapshot


class HistoryWriter(Protocol):
    ha_version: str
    tables: RecorderTables | None
    """The recorder's states and 5-minute rows, or None if this writer can't reach them."""
    adds_and_deletes_statistics: bool
    """Whether add_statistic and delete_statistic work: they need tables."""

    def get_statistics_metadata(self, statistic_id: str) -> dict:
        """As HistoryReader's."""

    def statistics_during_period(
        self, statistic_id: str, start: datetime, end: datetime, units: dict[str, str] | None = None
    ) -> list[dict]:
        """As HistoryReader's."""

    def refusal(self, statistic_id: str) -> str | None:
        """Why this writer can't replace a period of the statistic."""

    def require_writable(self, metadata: dict):
        """Raises UnsupportedStatisticError if rows with a backup's metadata can't be written as they are."""

    def replace_period(
        self, metadata: dict, start: datetime, end: datetime, rows: list[dict], recent: Snapshot | None = None
    ) -> float | None:
        """Makes the period hold exactly these hourly rows, and with recent, its 5-minute rows and states.

        The rows and metadata are as a backup has them. recent can run on past end, and needs tables.
        Returns the seconds the recorder's database was locked for recent.
        """

    def write_hours(self, metadata: dict, rows: list[dict]):
        """Adds the rows, or replaces those of the same hours. The other rows stay."""

    def shift_sums(self, metadata: dict, start: datetime, adjustment: float):
        """Adds adjustment to the sum of every hourly and 5-minute row from start on."""

    def stored_name(self, metadata: dict) -> str | None:
        """The name a statistic has once rows with this metadata are written."""

    def add_statistic(self, metadata: dict, metadata_id: int | None = None) -> int:
        """Adds a statistic with a backup's metadata, with no rows, and returns its ID: metadata_id if given.

        Raises UnsupportedStatisticError if another statistic has metadata_id.
        """

    def delete_statistic(self, statistic_id: str):
        """Deletes the statistic's metadata, and with it any rows it still has."""

    def holds_rows(self, statistic_id: str) -> bool:
        """Whether the statistic has any hourly or 5-minute row."""
