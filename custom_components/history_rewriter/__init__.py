"""Works out what a template sensor's history should have been, without leaving Home Assistant."""

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .actions import async_register_actions
from .const import DOMAIN
from .page import async_hide_page, async_set_up_page, async_show_page
from .recorder_runs import external_database_warning
from .replay import Replays
from .reports import Reports, ReportView

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    reports = Reports()
    hass.http.register_view(ReportView(reports))
    async_register_actions(hass, reports)
    await async_set_up_page(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry[Replays]) -> bool:
    entry.runtime_data = replays = Replays(hass)

    async def stop(_event: Event):
        await replays.async_stop()

    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, stop))
    if warning := external_database_warning(hass):
        _LOGGER.warning(warning)
    await async_show_page(hass, warning)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry[Replays]) -> bool:
    async_hide_page(hass)
    await entry.runtime_data.async_stop()
    return True
