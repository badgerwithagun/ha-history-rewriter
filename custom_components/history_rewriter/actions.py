"""The actions, for administrators only."""

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .replay import Replays
from .reports import Reports

BACKTEST_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): cv.entity_domain("sensor"),
        vol.Optional("template"): vol.Any(str, dict, list),
        vol.Optional("start"): cv.datetime,
        vol.Optional("end"): cv.datetime,
        vol.Optional("settings"): vol.Any(dict, list),
        vol.Optional("compare_with"): cv.string,
        vol.Optional("statistics_only", default=False): cv.boolean,
    }
)


def async_register_actions(hass: HomeAssistant, reports: Reports):
    async def backtest(call: ServiceCall) -> ServiceResponse:
        result = await _replays(hass).async_backtest(
            {
                "config_dir": hass.config.config_dir,
                "sensor": call.data["entity_id"],
                **{name: call.data.get(name) for name in ("template", "start", "end", "settings", "compare_with")},
                "statistics_only": call.data["statistics_only"],
            }
        )
        summary = result["summary"]
        return {
            "chart": reports.async_add(hass, result["report"]),
            "warnings": summary.pop("warnings"),
            "summary": summary,
        }

    async_register_admin_service(
        hass, DOMAIN, "backtest", backtest, BACKTEST_SCHEMA, supports_response=SupportsResponse.ONLY,
        description_placeholders={"raw_start": "{% raw %}", "raw_end": "{% endraw %}"},
    )


def _replays(hass: HomeAssistant) -> Replays:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError("History Rewriter isn't set up: add it under Devices & services")
    return entries[0].runtime_data
