"""A stand-in for Home Assistant's WebSocket API, backed by an in-memory recorder."""

import json
import threading
from datetime import datetime

import voluptuous as vol
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve


UNIT_CONVERSION_FACTORS = {("kWh", "Wh"): 1000, ("kWh", "kWh"): 1, ("Wh", "Wh"): 1}


def to_milliseconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp() * 1000


def iso_datetime(value):
    try:
        return datetime.fromisoformat(value) and value
    except (TypeError, ValueError):
        raise vol.Invalid(f"invalid datetime: {value!r}")


NUMBER = vol.Any(float, int)

STATISTIC_ROW_SCHEMA = vol.Schema(
    {
        vol.Required("start"): iso_datetime,
        vol.Optional("mean"): NUMBER,
        vol.Optional("min"): NUMBER,
        vol.Optional("max"): NUMBER,
        vol.Optional("last_reset", default=None): vol.Any(None, iso_datetime),
        vol.Optional("state"): NUMBER,
        vol.Optional("sum"): NUMBER,
    }
)

IMPORT_STATISTICS_SCHEMA = vol.Schema(
    {
        vol.Required("statistic_id"): str,
        vol.Required("source"): str,
        vol.Optional("name", default=None): vol.Any(None, str),
        vol.Required("unit_of_measurement"): vol.Any(None, str),
        vol.Required("has_mean"): bool,
        vol.Required("has_sum"): bool,
        vol.Required("stats"): [STATISTIC_ROW_SCHEMA],
    }
)
"""Spook 5.12.0's recorder.import_statistics schema."""


class FakeHomeAssistant:
    def __init__(self, access_token="valid-token", ha_version="2026.12.1", time_zone="Europe/Lisbon"):
        self.access_token = access_token
        self.ha_version = ha_version
        self.time_zone = time_zone
        self.states: dict[str, dict] = {}
        self.metadata: dict[str, dict] = {}
        self.display_units: dict[str, tuple[str | None, str | None]] = {}
        self.statistics: dict[str, dict[float, dict]] = {}
        self.history: dict[str, list[tuple[float, str, dict]]] = {}
        self.service_failure: dict | None = None
        self.imports: list[dict] = []
        self.sum_adjustments: list[dict] = []
        self.cleared_ranges: list[tuple[str, str, str]] = []
        self.on_clear = []
        """Called with (statistic_id, start, end) for each range cleared, as the recorder's database would be."""
        self.command_failures: dict[str, dict] = {}
        self.recorder_in_default_location = True
        self._server = None
        self._thread = None

    def add_statistic(self, metadata: dict, rows: list[dict], unit_class=None, display_unit_of_measurement=None):
        """Rows use ISO-8601 strings for start and last_reset, as a human would write them."""
        statistic_id = metadata["statistic_id"]
        self.display_units[statistic_id] = (unit_class, display_unit_of_measurement)
        self.metadata[statistic_id] = dict(metadata)
        self.statistics.setdefault(statistic_id, {})
        self._store_rows(statistic_id, rows)

    def add_history(self, entity_id: str, changes: list[tuple]):
        """Changes are (ISO-8601 time, state) or (time, state, attributes); none are kept before the first."""
        self.history[entity_id] = sorted(
            (datetime.fromisoformat(change[0]).timestamp(), change[1], change[2] if len(change) > 2 else {})
            for change in changes
        )

    def set_state(self, entity_id: str, state: str, attributes: dict | None = None):
        self.states[entity_id] = {"entity_id": entity_id, "state": state, "attributes": attributes or {}}

    def fail_command(self, command_type, code, message):
        self.command_failures[command_type] = {"code": code, "message": message}

    def fail_service_calls(self, code, message):
        self.service_failure = {"code": code, "message": message}

    @property
    def url(self):
        host, port = self._server.socket.getsockname()[:2]
        return f"ws://{host}:{port}/api/websocket"

    def __enter__(self):
        self._server = serve(self._handle_connection, "127.0.0.1", 0)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exception):
        self._server.shutdown()
        self._thread.join()

    def _store_rows(self, statistic_id, rows):
        for row in rows:
            start = to_milliseconds(row["start"])
            stored = {key: value for key, value in row.items() if key != "start"}
            if stored.get("last_reset") is not None:
                stored["last_reset"] = to_milliseconds(stored["last_reset"])
            self.statistics[statistic_id][start] = stored

    def _handle_connection(self, connection):
        connection.send(json.dumps({"type": "auth_required", "ha_version": self.ha_version}))
        auth = json.loads(connection.recv())
        if auth.get("type") != "auth" or auth.get("access_token") != self.access_token:
            connection.send(json.dumps({"type": "auth_invalid", "message": "Invalid access token or password"}))
            return
        connection.send(json.dumps({"type": "auth_ok", "ha_version": self.ha_version}))
        try:
            for raw_message in connection:
                message = json.loads(raw_message)
                connection.send(json.dumps(self._respond(message)))
        except ConnectionClosed:
            pass

    def _respond(self, message):
        handler = {
            "recorder/get_statistics_metadata": self._get_statistics_metadata,
            "recorder/statistics_during_period": self._statistics_during_period,
            "call_service": self._call_service,
            "get_config": self._get_config,
            "recorder/info": self._recorder_info,
            "get_states": self._get_states,
            "history/history_during_period": self._history_during_period,
            "recorder/adjust_sum_statistics": self._adjust_sum_statistics,
            "recorder/clear_statistics": self._clear_statistics,
        }.get(message["type"])
        if handler is None:
            return self._error(message, "unknown_command", "Unknown command.")
        if failure := self.command_failures.get(message["type"]):
            return self._error(message, failure["code"], failure["message"])
        try:
            result = handler(message)
        except FakeServiceError as error:
            return self._error(message, error.code, error.message)
        return {"id": message["id"], "type": "result", "success": True, "result": result}

    @staticmethod
    def _error(message, code, text):
        return {"id": message["id"], "type": "result", "success": False, "error": {"code": code, "message": text}}

    def _recorder_info(self, message):
        return {"db_in_default_location": self.recorder_in_default_location}

    def _get_config(self, message):
        return {"time_zone": self.time_zone, "version": self.ha_version, "unit_system": {"length": "km"}}

    def _get_states(self, message):
        return list(self.states.values())

    def _get_statistics_metadata(self, message):
        return [
            {
                "statistic_id": metadata["statistic_id"],
                "source": metadata["source"],
                "name": metadata["name"],
                "statistics_unit_of_measurement": metadata["unit_of_measurement"],
                "display_unit_of_measurement": self._display_unit(statistic_id),
                "unit_class": self.display_units[statistic_id][0],
                "mean_type": metadata["mean_type"],
                "has_mean": metadata["mean_type"] != 0,
                "has_sum": metadata["has_sum"],
            }
            for statistic_id, metadata in self.metadata.items()
            if statistic_id in message["statistic_ids"]
        ]

    def _statistics_during_period(self, message):
        assert message["period"] == "hour"
        period_start = to_milliseconds(message["start_time"])
        period_end = to_milliseconds(message["end_time"])
        result = {}
        for statistic_id in message["statistic_ids"]:
            if statistic_id not in self.metadata:
                continue
            factor = self._conversion_factor(statistic_id, message.get("units", {}))
            rows = [
                {"start": start, "end": start + 3_600_000}
                | {statistic_type: self._convert(stored.get(statistic_type), statistic_type, factor)
                   for statistic_type in message["types"]}
                for start, stored in sorted(self.statistics.get(statistic_id, {}).items())
                if period_start <= start < period_end
            ]
            if rows:
                result[statistic_id] = rows
        return result

    def _history_during_period(self, message):
        """As Home Assistant's compressed history: the state at start_time first, timed at start_time."""
        assert message.get("minimal_response", False) is False and message.get("no_attributes", False) is False
        assert message.get("significant_changes_only") is False
        start = datetime.fromisoformat(message["start_time"]).timestamp()
        end = datetime.fromisoformat(message["end_time"]).timestamp()
        result = {}
        for entity_id in message["entity_ids"]:
            changes = self.history.get(entity_id, [])
            before = [change for change in changes if change[0] < start]
            during = [change for change in changes if start <= change[0] < end]
            if message.get("include_start_time_state", True) and before:
                during = [(start, before[-1][1], before[-1][2])] + during
            if during:
                result[entity_id] = [{"s": state, "a": attributes, "lu": time} for time, state, attributes in during]
        return result

    def _adjust_sum_statistics(self, message):
        """Home Assistant also shifts the 5-minute rows from start_time, which the recorder carries the sum on from."""
        statistic_id = message["statistic_id"]
        if statistic_id not in self.metadata:
            raise FakeServiceError("unknown_statistic_id", "Unknown statistic ID")
        if message["adjustment_unit_of_measurement"] != self.metadata[statistic_id]["unit_of_measurement"]:
            raise FakeServiceError("invalid_units", "Can't convert units")
        start = to_milliseconds(message["start_time"])
        for row_start, row in self.statistics[statistic_id].items():
            if row_start >= start:
                row["sum"] += message["adjustment"]
        self.sum_adjustments.append(
            {"statistic_id": statistic_id, "start_time": message["start_time"], "adjustment": message["adjustment"]}
        )
        return None

    def _clear_statistics(self, message):
        """As Home Assistant 2026.12: with a range, the rows overlapping it; without one, the whole statistic."""
        if "start_time" not in message:
            for statistic_id in message["statistic_ids"]:
                self.metadata.pop(statistic_id, None)
                self.statistics.pop(statistic_id, None)
            return None
        start = to_milliseconds(message["start_time"])
        end = to_milliseconds(message["end_time"])
        if start >= end:
            raise FakeServiceError("invalid_time_range", "start_time must be before end_time")
        for statistic_id in message["statistic_ids"]:
            rows = self.statistics.get(statistic_id, {})
            for row_start in [row_start for row_start in rows if start - 3_600_000 < row_start < end]:
                del rows[row_start]
            self.cleared_ranges.append((statistic_id, message["start_time"], message["end_time"]))
            for callback in self.on_clear:
                callback(statistic_id, start / 1000, end / 1000)
        return None

    def _display_unit(self, statistic_id):
        return self.display_units[statistic_id][1] or self.metadata[statistic_id]["unit_of_measurement"]

    def _conversion_factor(self, statistic_id, requested_units):
        """Like HA, convert to the display unit unless units names another for the unit class."""
        unit_class = self.display_units[statistic_id][0]
        if unit_class is None:
            return 1
        statistics_unit = self.metadata[statistic_id]["unit_of_measurement"]
        target_unit = requested_units.get(unit_class, self._display_unit(statistic_id))
        return UNIT_CONVERSION_FACTORS[(statistics_unit, target_unit)]

    @staticmethod
    def _convert(value, statistic_type, factor):
        if value is None or statistic_type == "last_reset":
            return value
        return value * factor

    def _call_service(self, message):
        assert (message["domain"], message["service"]) == ("recorder", "import_statistics")
        if self.service_failure:
            raise FakeServiceError(**self.service_failure)
        try:
            service_data = IMPORT_STATISTICS_SCHEMA(message["service_data"])
        except vol.Invalid as error:
            raise FakeServiceError("service_validation_error", str(error))
        self.metadata[service_data["statistic_id"]] |= {
            "name": service_data["name"] or service_data["statistic_id"],
            "mean_type": 1 if service_data["has_mean"] else 0,
            "has_sum": service_data["has_sum"],
        }
        self._store_rows(service_data["statistic_id"], service_data["stats"])
        self.imports.append(service_data)
        return {"context": {"id": "fake"}, "response": None}


class FakeServiceError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message
