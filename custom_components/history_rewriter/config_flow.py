"""Setup needs no answers: the integration works on Home Assistant's own recorder."""

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback

from .const import CONF_FOLDER, DEFAULT_FOLDER, DOMAIN


class HistoryRewriterConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user")
        return self.async_create_entry(title="History Rewriter", data={})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HistoryRewriterOptionsFlow()


class HistoryRewriterOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        folder = self.config_entry.options.get(CONF_FOLDER, DEFAULT_FOLDER)
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema({vol.Required(CONF_FOLDER, default=folder): str})
        )
