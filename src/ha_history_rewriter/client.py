"""Client for Home Assistant's WebSocket API."""

import itertools
import json
from contextlib import contextmanager
from datetime import datetime

from websockets.sync.client import connect as websocket_connect

from .backup import CIRCULAR_MEAN, UnsupportedStatisticError
from .reader import CommandReader, HomeAssistantError, StateChange, UnknownStatisticError


class AuthenticationError(Exception):
    pass


class HomeAssistantClient(CommandReader):
    """A HistoryReader that also writes hourly statistics, through Spook and the recorder's WebSocket commands."""

    recorder_waits = False
    """The recorder goes on compiling statistics between this client's writes."""
    names_unnamed_statistics = True
    """Spook gives a statistic without a name its ID as one."""

    def __init__(self, connection, ha_version: str):
        self._connection = connection
        self.ha_version = ha_version
        self._message_ids = itertools.count(1)

    @classmethod
    @contextmanager
    def connect(cls, url: str, access_token: str):
        with websocket_connect(url, max_size=None) as connection:
            json.loads(connection.recv())
            connection.send(json.dumps({"type": "auth", "access_token": access_token}))
            auth_reply = json.loads(connection.recv())
            if auth_reply["type"] != "auth_ok":
                raise AuthenticationError(auth_reply.get("message", auth_reply["type"]))
            yield cls(connection, auth_reply["ha_version"])

    def require_importable(self, metadata: dict):
        if metadata["mean_type"] == CIRCULAR_MEAN:
            raise UnsupportedStatisticError(
                f"{metadata['statistic_id']} has a circular mean, which Spook would import as arithmetic"
            )

    def import_statistics(self, metadata: dict, rows: list[dict]):
        """metadata and rows are as a backup holds them."""
        self.require_importable(metadata)
        self._command(
            "call_service",
            domain="recorder",
            service="import_statistics",
            service_data={**_spook_metadata(metadata), "stats": [_spook_row(row) for row in rows]},
        )

    def adjust_sum_statistics(self, statistic_id: str, start: datetime, adjustment: float, unit: str | None):
        """Adds adjustment to the sum of every hourly and 5-minute row from start on."""
        self._command(
            "recorder/adjust_sum_statistics",
            statistic_id=statistic_id,
            start_time=start.isoformat(),
            adjustment=adjustment,
            adjustment_unit_of_measurement=unit,
        )

    def clear_statistics(self, statistic_id: str, start: datetime, end: datetime):
        """Deletes the hourly and 5-minute rows from start until end: without both, HA deletes the whole statistic."""
        self._command(
            "recorder/clear_statistics",
            statistic_ids=[statistic_id],
            start_time=start.isoformat(),
            end_time=end.isoformat(),
        )

    def _command(self, command_type: str, **fields):
        message_id = next(self._message_ids)
        self._connection.send(json.dumps({"id": message_id, "type": command_type, **fields}))
        reply = json.loads(self._connection.recv())
        if not reply["success"]:
            raise HomeAssistantError(reply["error"]["code"], reply["error"]["message"])
        return reply["result"]


def _spook_metadata(metadata: dict) -> dict:
    """Spook takes has_mean, not mean_type, and imports has_mean as an arithmetic mean."""
    return {name: value for name, value in metadata.items() if name != "mean_type"} | {
        "has_mean": metadata["mean_type"] != 0
    }


def _spook_row(row: dict) -> dict:
    """Spook rejects null for every field except last_reset; leaving them out means the same."""
    return {field: value for field, value in row.items() if value is not None}
