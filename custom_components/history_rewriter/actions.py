"""The actions, for administrators only."""

from datetime import datetime
from pathlib import Path

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from .const import CONF_FOLDER, DEFAULT_FOLDER, DOMAIN
from .ha_history_rewriter.plan_json import plan_from_json
from .ha_history_rewriter.remap import RemapWrite
from .ha_history_rewriter.rewrite import CYCLES, StatisticWrite
from .recorder_runs import async_read, async_write, write_refusal
from .replay import Replays
from .reports import Reports

REPLAY_FIELDS = {
    vol.Required("entity_id"): cv.entity_domain("sensor"),
    vol.Optional("template"): vol.Any(str, dict, list),
    vol.Optional("start"): cv.datetime,
    vol.Optional("end"): cv.datetime,
    vol.Optional("settings"): vol.Any(dict, list),
    vol.Optional("statistics_only", default=False): cv.boolean,
}
BACKTEST_SCHEMA = vol.Schema(REPLAY_FIELDS | {vol.Optional("compare_with"): cv.string})
REWRITE_SCHEMA = vol.Schema(REPLAY_FIELDS | {
    vol.Optional("utility_meters", default=dict): {cv.string: vol.Any(None, vol.In(CYCLES))},
    vol.Optional("energy_costs", default=dict): {cv.string: vol.Any(vol.Coerce(float), cv.entity_domain("sensor"))},
    vol.Optional("write", default=False): cv.boolean,
})
REMAP_SCHEMA = vol.Schema({
    vol.Required("statistic_id"): cv.string,
    vol.Required("table"): cv.string,
    vol.Optional("sums", default=list): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("start"): cv.datetime,
    vol.Optional("end"): cv.datetime,
    vol.Optional("write", default=False): cv.boolean,
})
EXPORT_SCHEMA = vol.Schema({
    vol.Required("statistic_id"): cv.string,
    vol.Optional("start"): cv.datetime,
    vol.Optional("end"): cv.datetime,
})
BACKUP_SCHEMA = vol.Schema({vol.Required("backup"): cv.string})


def async_register_actions(hass: HomeAssistant, reports: Reports):
    async def backtest(call: ServiceCall) -> ServiceResponse:
        replays = _entry(hass).runtime_data
        with replays.only_run(f"A replay of {call.data['entity_id']}"):
            result = await replays.async_replay(
                _replay_request(hass, call, "backtest") | {"compare_with": call.data.get("compare_with")}
            )
        return _replay_response(result)

    async def rewrite(call: ServiceCall) -> ServiceResponse:
        entry = _entry(hass)
        replays = entry.runtime_data
        folder = _folder(hass, entry)
        with replays.only_run(f"A rewrite of {call.data['entity_id']}"):
            refusal = write_refusal(hass)
            if refusal and call.data["write"]:
                raise ServiceValidationError(refusal)
            result = await replays.async_replay(_replay_request(hass, call, "rewrite") | {
                name: call.data[name] for name in ("utility_meters", "energy_costs")
            })
            if call.data["write"]:
                backup, writes = await async_write(
                    hass, folder, lambda runs: runs.rewrite(plan_from_json(result["plan"]))
                )
                outcome = {"written": True, "backup": backup}
            else:
                writes = await async_read(hass, folder, lambda runs: runs.preview(plan_from_json(result["plan"])))
                refusals = [refusal] if refusal else []
                refusals += [reason for statistic_write in writes for reason in statistic_write.refusals]
                outcome = {"written": False, "refusals": refusals}
        return outcome | {"statistics": [_counts(write) for write in writes]} | _replay_response(result)

    async def remap(call: ServiceCall) -> ServiceResponse:
        entry = _entry(hass)
        folder = _folder(hass, entry)
        statistic_id = call.data["statistic_id"]
        request = (call.data["table"], statistic_id, *_period(call), call.data["sums"])
        with entry.runtime_data.only_run(f"A remap of {statistic_id}"):
            if call.data["write"]:
                backup, result = await async_write(hass, folder, lambda runs: runs.remap(*request))
                outcome = {"written": True, "backup": backup}
            else:
                result = await async_read(hass, folder, lambda runs: runs.preview_remap(*request))
                refusal = write_refusal(hass)
                outcome = {"written": False, "refusals": [refusal] if refusal else []}
        return outcome | {
            "hourly_end": result.hourly_end.isoformat(),
            "recent_end": result.cutoff.isoformat(),
            "statistics": [_remap_counts(write) for write in result.writes],
        }

    async def undo(call: ServiceCall) -> ServiceResponse:
        entry = _entry(hass)
        name = call.data["backup"]
        with entry.runtime_data.only_run(f"An undo of {name}"):
            backups = await async_write(hass, _folder(hass, entry), lambda runs: runs.undo(name))
        return {"restored": [_backup_counts(backup) for backup in backups]}

    async def export(call: ServiceCall) -> ServiceResponse:
        entry = _entry(hass)
        statistic_id = call.data["statistic_id"]
        start, end = _period(call)
        with entry.runtime_data.only_run(f"An export of {statistic_id}"):
            name, backup = await async_read(
                hass, _folder(hass, entry), lambda runs: runs.export(statistic_id, start, end)
            )
        return {"backup": name, "exported": _backup_counts(backup)}

    async def restore(call: ServiceCall) -> ServiceResponse:
        entry = _entry(hass)
        name = call.data["backup"]
        with entry.runtime_data.only_run(f"A restore of {name}"):
            replaced, backups = await async_write(hass, _folder(hass, entry), lambda runs: runs.restore(name))
        return {"replaced": replaced, "restored": [_backup_counts(backup) for backup in backups]}

    def _replay_response(result: dict) -> dict:
        summary = result["summary"]
        return {
            "chart": reports.async_add(hass, result["report"]),
            "warnings": summary.pop("warnings"),
            "summary": summary,
        }

    for name, action, schema, supports_response in (
        ("backtest", backtest, BACKTEST_SCHEMA, SupportsResponse.ONLY),
        ("rewrite", rewrite, REWRITE_SCHEMA, SupportsResponse.OPTIONAL),
        ("remap", remap, REMAP_SCHEMA, SupportsResponse.OPTIONAL),
        ("undo", undo, BACKUP_SCHEMA, SupportsResponse.OPTIONAL),
        ("export", export, EXPORT_SCHEMA, SupportsResponse.OPTIONAL),
        ("restore", restore, BACKUP_SCHEMA, SupportsResponse.OPTIONAL),
    ):
        async_register_admin_service(
            hass, DOMAIN, name, action, schema, supports_response=supports_response,
            description_placeholders={"raw_start": "{% raw %}", "raw_end": "{% endraw %}"},
        )


def _entry(hass: HomeAssistant) -> ConfigEntry[Replays]:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError("History Rewriter isn't set up: add it under Devices & services")
    return entries[0]


def _folder(hass: HomeAssistant, entry: ConfigEntry) -> Path:
    return Path(hass.config.path(entry.options.get(CONF_FOLDER, DEFAULT_FOLDER)))


def _period(call: ServiceCall) -> tuple[datetime | None, datetime | None]:
    return tuple(dt_util.as_utc(at) if (at := call.data.get(name)) else None for name in ("start", "end"))


def _replay_request(hass: HomeAssistant, call: ServiceCall, action: str) -> dict:
    return {
        "action": action,
        "config_dir": hass.config.config_dir,
        "sensor": call.data["entity_id"],
        **{name: call.data.get(name) for name in ("template", "start", "end", "settings")},
        "statistics_only": call.data["statistics_only"],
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


def _remap_counts(write: RemapWrite) -> dict:
    return {
        "statistic_id": write.statistic_id,
        "hours": write.hours,
        "five_minute_rows": write.five_minute_rows,
        "states": write.states,
        "values_outside_table": write.outside_table,
        "later_sums_shifted_by": write.sum_change,
    }


def _backup_counts(backup: dict) -> dict:
    recorder = backup.get("recorder", {})
    return {
        **{name: backup[name] for name in ("statistic_id", "period_start", "period_end")},
        "hours": len(backup["rows"]),
        "five_minute_rows": len(recorder.get("five_minute_rows", [])),
        "states": len(recorder.get("states", [])),
    }
