"""Answers the five commands a replay reads history with, as Home Assistant's WebSocket API does.

The answers match so that a replay gives the command line's results.
"""

from datetime import datetime

from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.statistics import async_list_statistic_ids, statistics_during_period
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_bytes


async def async_answer(hass: HomeAssistant, command: dict) -> bytes:
    """The command's result, as JSON."""
    match command["type"]:
        case "recorder/get_statistics_metadata":
            return json_bytes(await async_list_statistic_ids(hass, set(command["statistic_ids"])))
        case "recorder/statistics_during_period":
            return await get_instance(hass).async_add_executor_job(_statistics, hass, command)
        case "history/history_during_period":
            return await get_instance(hass).async_add_executor_job(_history, hass, command)
        case "get_config":
            return json_bytes(hass.config.as_dict())
        case "get_states":
            return json_bytes([state.as_dict() for state in hass.states.async_all()])
        case unknown:
            raise ValueError(f"Not a read a replay may make: {unknown}")


def _statistics(hass: HomeAssistant, command: dict) -> bytes:
    result = statistics_during_period(
        hass, datetime.fromisoformat(command["start_time"]), datetime.fromisoformat(command["end_time"]),
        set(command["statistic_ids"]), command["period"], command.get("units"), set(command["types"]),
    )
    for rows in result.values():
        for row in rows:
            for time in ("start", "end", "last_reset"):
                if row.get(time) is not None:
                    row[time] = int(row[time] * 1000)
    return json_bytes(result)


def _history(hass: HomeAssistant, command: dict) -> bytes:
    return json_bytes(
        history.get_significant_states(
            hass, datetime.fromisoformat(command["start_time"]), datetime.fromisoformat(command["end_time"]),
            command["entity_ids"],
            include_start_time_state=command["include_start_time_state"],
            significant_changes_only=command["significant_changes_only"],
            minimal_response=command["minimal_response"],
            no_attributes=command["no_attributes"],
            compressed_state_format=True,
        )
    )
