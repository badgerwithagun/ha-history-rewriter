"""Runs that the actions and the sidebar page share."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .const import CONF_FOLDER, DEFAULT_FOLDER, DOMAIN
from .ha_history_rewriter.plan_json import plan_from_json
from .ha_history_rewriter.rewrite import StatisticWrite
from .recorder_runs import async_read, async_write, write_refusal
from .replay import Replays


def loaded_entry(hass: HomeAssistant) -> ConfigEntry[Replays]:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError("History Rewriter isn't set up: add it under Devices & services")
    return entries[0]


def run_folder(hass: HomeAssistant, entry: ConfigEntry) -> Path:
    return Path(hass.config.path(entry.options.get(CONF_FOLDER, DEFAULT_FOLDER)))


def replay_request(
    hass: HomeAssistant, action: str, entity_id: str, *, template: str | dict | list | None = None,
    start: datetime | None = None, end: datetime | None = None, settings: dict | list | None = None,
    statistics_only: bool = False,
) -> dict:
    return {
        "action": action, "config_dir": hass.config.config_dir, "sensor": entity_id, "template": template,
        "start": start, "end": end, "settings": settings, "statistics_only": statistics_only,
    }


async def async_rewrite(
    hass: HomeAssistant, request: dict, write: bool, on_progress: Callable[[int, int], None] | None = None,
    previewed_template: str | None = None,
) -> tuple[dict, dict]:
    """What was written, or would be, and the replay's result.

    request is a replay_request with derived statistics. previewed_template is the template_sha256 of the
    preview's result: a write from another definition is refused.
    """
    entry = loaded_entry(hass)
    replays = entry.runtime_data
    folder = run_folder(hass, entry)
    with replays.only_run(f"A rewrite of {request['sensor']}"):
        refusal = write_refusal(hass)
        if refusal and write:
            raise ServiceValidationError(refusal)
        result = await replays.async_replay(request, on_progress)
        if previewed_template not in (None, result["template_sha256"]):
            raise ServiceValidationError("The sensor's definition has changed since the preview: preview again")
        if write:
            backup, writes = await async_write(hass, folder, lambda runs: runs.rewrite(plan_from_json(result["plan"])))
            outcome = {"written": True, "backup": backup}
        else:
            writes = await async_read(hass, folder, lambda runs: runs.preview(plan_from_json(result["plan"])))
            refusals = [refusal] if refusal else []
            refusals += [reason for statistic_write in writes for reason in statistic_write.refusals]
            outcome = {"written": False, "refusals": refusals}
    return outcome | {"statistics": [_counts(statistic_write) for statistic_write in writes]}, result


async def async_undo(hass: HomeAssistant, name: str) -> dict:
    entry = loaded_entry(hass)
    with entry.runtime_data.only_run(f"An undo of {name}"):
        backups = await async_write(hass, run_folder(hass, entry), lambda runs: runs.undo(name))
    return {"restored": [backup_counts(backup) for backup in backups]}


def _counts(write: StatisticWrite) -> dict:
    return {
        "statistic_id": write.statistic_id,
        "period_end": write.period_end.isoformat(),
        "hours_overwritten": len(write.overwritten_hours),
        "hours_added": len(write.new_hours),
        "hours_cleared": len(write.cleared_hours),
        "later_sums_shifted_by": write.sum_adjustment,
        "five_minute_rows": write.five_minute_rows,
        "states": write.states,
    }


def backup_counts(backup: dict) -> dict:
    recorder = backup.get("recorder", {})
    return {
        **{name: backup[name] for name in ("statistic_id", "period_start", "period_end")},
        "hours": len(backup["rows"]),
        "five_minute_rows": len(recorder.get("five_minute_rows", [])),
        "states": len(recorder.get("states", [])),
    }
