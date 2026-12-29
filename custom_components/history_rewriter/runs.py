"""Runs that the actions and the sidebar page share."""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import CONF_FOLDER, DEFAULT_FOLDER, DOMAIN
from .ha_history_rewriter.plan_json import plan_from_json
from .ha_history_rewriter.remap import RemapWrite
from .ha_history_rewriter.rewrite import StatisticWrite, last_settled_hour
from .recorder_runs import async_read, async_write, external_database_warning, write_refusal
from .replay import Replays
from .run_folder import BackupFile, backup_counts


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
    statistics_only: bool = False, from_action: bool = False,
) -> dict:
    """from_action says that Home Assistant rendered any templates in the fields."""
    return {
        "action": action, "config_dir": hass.config.config_dir, "sensor": entity_id, "template": template,
        "start": start, "end": end, "settings": settings, "statistics_only": statistics_only,
        "from_action": from_action,
    }


async def async_rewrite(
    hass: HomeAssistant, request: dict, write: bool, on_progress: Callable[[int, int], None] | None = None
) -> tuple[dict, dict]:
    """What was written, or would be, and the replay's result. request is a replay_request with derived statistics."""
    entry = loaded_entry(hass)
    replays = entry.runtime_data
    folder = run_folder(hass, entry)
    with replays.only_run(f"A rewrite of {request['sensor']}"):
        refusal = write_refusal(hass)
        if refusal and write:
            raise ServiceValidationError(refusal)
        if request["end"] is None and external_database_warning(hass):
            request = request | {"end": last_settled_hour(dt_util.utcnow())}
        result = await replays.async_replay(request, on_progress)
        if write:
            backup, writes = await async_write(hass, folder, lambda runs: runs.rewrite(plan_from_json(result["plan"])))
            outcome = {"written": True, "backup": backup}
        else:
            writes = await async_read(hass, folder, lambda runs: runs.preview(plan_from_json(result["plan"])))
            refusals = [refusal] if refusal else []
            refusals += [reason for statistic_write in writes for reason in statistic_write.refusals]
            outcome = {"written": False, "refusals": refusals}
    return outcome | {"statistics": [_counts(statistic_write) for statistic_write in writes]}, result


async def async_remap(
    hass: HomeAssistant, statistic_id: str, table: str, sums: list[str], write: bool,
    start: datetime | None = None, end: datetime | None = None,
) -> dict:
    entry = loaded_entry(hass)
    folder = run_folder(hass, entry)
    request = (table, statistic_id, _as_local(start), _as_local(end), sums)
    with entry.runtime_data.only_run(f"A remap of {statistic_id}"):
        if write:
            backup, result = await async_write(hass, folder, lambda runs: runs.remap(*request))
            outcome = {"written": True, "backup": backup}
        else:
            result = await async_read(hass, folder, lambda runs: runs.preview_remap(*request))
            refusal = write_refusal(hass)
            outcome = {"written": False, "refusals": [refusal] if refusal else []}
    return outcome | {
        "hourly_end": result.hourly_end.isoformat(),
        "recent_end": result.cutoff.isoformat(),
        "statistics": [_remap_counts(remap_write) for remap_write in result.writes],
    }


async def async_export(
    hass: HomeAssistant, statistic_id: str, start: datetime | None = None, end: datetime | None = None
) -> dict:
    entry = loaded_entry(hass)
    with entry.runtime_data.only_run(f"An export of {statistic_id}"):
        name, backup = await async_read(
            hass, run_folder(hass, entry), lambda runs: runs.export(statistic_id, _as_local(start), _as_local(end))
        )
    return {"backup": name, "exported": backup_counts(backup)}


async def async_restore(hass: HomeAssistant, name: str) -> dict:
    entry = loaded_entry(hass)
    with entry.runtime_data.only_run(f"A restore of {name}"):
        replaced, backups = await async_write(hass, run_folder(hass, entry), lambda runs: runs.restore(name))
    return {"replaced": replaced, "restored": [backup_counts(backup) for backup in backups]}


async def async_newest_backups(hass: HomeAssistant, count: int) -> dict:
    """It changes nothing, so it can be read while a run goes on."""
    folder = run_folder(hass, loaded_entry(hass))

    def read(runs) -> dict:
        files, total = runs.newest(count)
        return {"folder": str(folder), "total": total, "backups": [_file_summary(file) for file in files]}

    return await async_read(hass, folder, read)


async def async_undo(hass: HomeAssistant, name: str) -> dict:
    entry = loaded_entry(hass)
    with entry.runtime_data.only_run(f"An undo of {name}"):
        backups = await async_write(hass, run_folder(hass, entry), lambda runs: runs.undo(name))
    return {"restored": [backup_counts(backup) for backup in backups]}


def _as_local(at: datetime | None) -> datetime | None:
    return None if at is None else dt_util.as_local(at)


def _file_summary(file: BackupFile) -> dict:
    return {
        "name": file.name, "made_by": file.made_by, "undone": file.undone, "error": file.error,
        "made_at": file.made_at, "statistics": file.statistics,
    }


def _remap_counts(write: RemapWrite) -> dict:
    return {
        "statistic_id": write.statistic_id,
        "hours": write.hours,
        "five_minute_rows": write.five_minute_rows,
        "states": write.states,
        "values_outside_table": write.outside_table,
        "later_sums_shifted_by": write.sum_change,
    }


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
