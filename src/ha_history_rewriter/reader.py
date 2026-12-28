"""What planning reads from Home Assistant, however it's reached: the CLI's WebSocket client is one reader."""

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import NamedTuple, Protocol

EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)


class StateChange(NamedTuple):
    at: datetime
    state: str
    attributes: dict


class HomeAssistantError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


class UnknownStatisticError(Exception):
    pass


class HistoryReader(Protocol):
    """Rows, metadata, configuration and states are as Home Assistant's WebSocket API gives them."""

    def get_statistics_metadata(self, statistic_id: str) -> dict:
        """Raises UnknownStatisticError if there is no such statistic."""

    def statistics_during_period(
        self, statistic_id: str, start: datetime, end: datetime, units: dict[str, str] | None = None
    ) -> list[dict]:
        """units maps a unit class to the unit wanted; without it HA converts to the display unit."""

    def history_during_period(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[StateChange]]:
        """Every recorded change, attributes included, led by the state each entity had at start (timed at start).

        Entities with no recorded state before end are left out; changes older than the recorder keeps are gone.
        """

    def get_config(self) -> dict: ...

    def get_states(self) -> dict[str, dict]:
        """Each entity's current state, by entity ID."""


class CommandReader(ABC):
    """A HistoryReader over anything that answers Home Assistant's WebSocket commands."""

    def get_statistics_metadata(self, statistic_id: str) -> dict:
        result = self._command("recorder/get_statistics_metadata", statistic_ids=[statistic_id])
        if not result:
            raise UnknownStatisticError(f"No statistics found for {statistic_id}")
        return result[0]

    def statistics_during_period(
        self, statistic_id: str, start: datetime, end: datetime, units: dict[str, str] | None = None
    ) -> list[dict]:
        """units maps a unit class to the unit wanted; without it HA converts to the display unit."""
        result = self._command(
            "recorder/statistics_during_period",
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            statistic_ids=[statistic_id],
            period="hour",
            types=["mean", "min", "max", "state", "sum", "last_reset"],
            **({"units": units} if units else {}),
        )
        return result.get(statistic_id, [])

    def history_during_period(
        self, entity_ids: list[str], start: datetime, end: datetime
    ) -> dict[str, list[StateChange]]:
        """Every recorded change, attributes included, led by the state each entity had at start (timed at start).

        Entities with no recorded state before end are left out; changes older than the recorder keeps are gone.
        """
        result = self._command(
            "history/history_during_period",
            start_time=start.isoformat(),
            end_time=end.isoformat(),
            entity_ids=entity_ids,
            include_start_time_state=True,
            significant_changes_only=False,
            minimal_response=False,
            no_attributes=False,
        )
        return {
            entity_id: [
                StateChange(datetime.fromtimestamp(change["lu"], timezone.utc), change["s"], change.get("a", {}))
                for change in changes
            ]
            for entity_id, changes in result.items()
        }

    def get_config(self) -> dict:
        return self._command("get_config")

    def get_states(self) -> dict[str, dict]:
        return {state["entity_id"]: state for state in self._command("get_states")}

    @abstractmethod
    def _command(self, command_type: str, **fields):
        """The command's result."""


def first_hour(reader: HistoryReader, statistic_id: str, end: datetime) -> datetime | None:
    rows = reader.statistics_during_period(statistic_id, EARLIEST, end)
    return datetime.fromtimestamp(rows[0]["start"] / 1000, timezone.utc) if rows else None
