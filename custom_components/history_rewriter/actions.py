"""The actions, for administrators only."""

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .ha_history_rewriter.rewrite import CYCLES
from .reports import Reports
from .runs import async_export, async_remap, async_restore, async_rewrite, async_undo, loaded_entry, replay_request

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
        return await async_remap(hass, **call.data)

    async def undo(call: ServiceCall) -> ServiceResponse:
        return await async_undo(hass, call.data["backup"])

    async def export(call: ServiceCall) -> ServiceResponse:
        return await async_export(hass, **call.data)

    async def restore(call: ServiceCall) -> ServiceResponse:
        return await async_restore(hass, call.data["backup"])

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


def _replay_request(hass: HomeAssistant, call: ServiceCall, action: str) -> dict:
    options = {name: call.data.get(name) for name in ("template", "start", "end", "settings")}
    return replay_request(
        hass, action, call.data["entity_id"], **options, statistics_only=call.data["statistics_only"], from_action=True
    )
