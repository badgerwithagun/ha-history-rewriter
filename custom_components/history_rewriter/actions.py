"""The actions, for administrators only."""

from datetime import datetime

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .ha_history_rewriter.remap import RemapWrite
from .ha_history_rewriter.rewrite import CYCLES
from .recorder_runs import async_read, async_write, write_refusal
from .reports import Reports
from .runs import async_rewrite, async_undo, backup_counts, loaded_entry, replay_request, run_folder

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
        replays = loaded_entry(hass).runtime_data
        with replays.only_run(f"A replay of {call.data['entity_id']}"):
            result = await replays.async_replay(
                _replay_request(hass, call, "backtest") | {"compare_with": call.data.get("compare_with")}
            )
        return _replay_response(result)

    async def rewrite(call: ServiceCall) -> ServiceResponse:
        request = _replay_request(hass, call, "rewrite") | {
            name: call.data[name] for name in ("utility_meters", "energy_costs")
        }
        outcome, result = await async_rewrite(hass, request, call.data["write"])
        return outcome | _replay_response(result)

    async def remap(call: ServiceCall) -> ServiceResponse:
        entry = loaded_entry(hass)
        folder = run_folder(hass, entry)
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
        return await async_undo(hass, call.data["backup"])

    async def export(call: ServiceCall) -> ServiceResponse:
        entry = loaded_entry(hass)
        statistic_id = call.data["statistic_id"]
        start, end = _period(call)
        with entry.runtime_data.only_run(f"An export of {statistic_id}"):
            name, backup = await async_read(
                hass, run_folder(hass, entry), lambda runs: runs.export(statistic_id, start, end)
            )
        return {"backup": name, "exported": backup_counts(backup)}

    async def restore(call: ServiceCall) -> ServiceResponse:
        entry = loaded_entry(hass)
        name = call.data["backup"]
        with entry.runtime_data.only_run(f"A restore of {name}"):
            replaced, backups = await async_write(hass, run_folder(hass, entry), lambda runs: runs.restore(name))
        return {"replaced": replaced, "restored": [backup_counts(backup) for backup in backups]}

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


def _period(call: ServiceCall) -> tuple[datetime | None, datetime | None]:
    return tuple(dt_util.as_utc(at) if (at := call.data.get(name)) else None for name in ("start", "end"))


def _replay_request(hass: HomeAssistant, call: ServiceCall, action: str) -> dict:
    options = {name: call.data.get(name) for name in ("template", "start", "end", "settings")}
    return replay_request(
        hass, action, call.data["entity_id"], **options, statistics_only=call.data["statistics_only"], from_action=True
    )


def _remap_counts(write: RemapWrite) -> dict:
    return {
        "statistic_id": write.statistic_id,
        "hours": write.hours,
        "five_minute_rows": write.five_minute_rows,
        "states": write.states,
        "values_outside_table": write.outside_table,
        "later_sums_shifted_by": write.sum_change,
    }
