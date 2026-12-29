"""Client for Home Assistant's WebSocket API."""

import itertools
import json
from contextlib import contextmanager
from datetime import datetime

from websockets.sync.client import connect as websocket_connect

from .reader import CommandReader, HomeAssistantError, StateChange, UnknownStatisticError


class AuthenticationError(Exception):
    pass


class HomeAssistantClient(CommandReader):
    """A HistoryReader that also sends Spook's and the recorder's commands for writing hourly statistics."""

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

    def import_statistics(self, metadata: dict, rows: list[dict]):
        """metadata and rows are as Spook's action takes them."""
        self._command(
            "call_service",
            domain="recorder",
            service="import_statistics",
            service_data={**metadata, "stats": rows},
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

    def recorder_is_in_config_folder(self) -> bool:
        """Whether the recorder uses home-assistant_v2.db in the config folder, and no other database."""
        return self._command("recorder/info")["db_in_default_location"]

    def _command(self, command_type: str, **fields):
        message_id = next(self._message_ids)
        self._connection.send(json.dumps({"id": message_id, "type": command_type, **fields}))
        reply = json.loads(self._connection.recv())
        if not reply["success"]:
            raise HomeAssistantError(reply["error"]["code"], reply["error"]["message"])
        return reply["result"]
