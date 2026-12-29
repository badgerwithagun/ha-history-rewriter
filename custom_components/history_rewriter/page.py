"""The sidebar page: its panel, and the WebSocket commands it calls."""

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import voluptuous as vol
import yaml
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .ha_history_rewriter.backtest_errors import BacktestError
from .ha_history_rewriter.config_folder import find_template
from .ha_history_rewriter.rewrite import CYCLES
from .replay import MissingInputsError
from .runs import (
    async_export, async_newest_backups, async_remap, async_restore, async_rewrite, async_undo, loaded_entry,
    replay_request,
)

_LOGGER = logging.getLogger(__name__)
SCRIPT = Path(__file__).parent / "page.js"
SCRIPT_URL = "/history_rewriter/page.js"
URL_PATH = "history-rewriter"
PERIOD = {vol.Optional("start"): cv.datetime, vol.Optional("end"): cv.datetime}
PREVIEW_SCHEMA = PERIOD | {
    vol.Required("entity_id"): cv.entity_domain("sensor"),
    vol.Optional("template"): str,
    vol.Optional("settings"): {cv.entity_id: vol.Any(str, int, float, bool)},
    vol.Optional("utility_meters"): {cv.string: vol.Any(None, vol.In(CYCLES))},
    vol.Optional("energy_costs"): {cv.string: vol.Any(vol.Coerce(float), cv.entity_domain("sensor"))},
}
PREVIEW_REMAP_SCHEMA = PERIOD | {
    vol.Required("statistic_id"): cv.string,
    vol.Required("table"): cv.string,
    vol.Optional("sums"): [cv.string],
}
TABS = ("recalculate", "remap", "backups")


class PageRuns:
    """The page's latest run, kept so that closing the page neither stops it nor loses its result."""

    def __init__(self, hass: HomeAssistant):
        self._hass = hass
        self._listeners: set[Callable[[dict | None], None]] = set()
        self.latest: dict | None = None

    @callback
    def async_listen(self, listener: Callable[[dict | None], None]) -> Callable[[], None]:
        """Calls listener with the latest run now, and each time it changes."""
        self._listeners.add(listener)
        listener(self.latest)
        return lambda: self._listeners.discard(listener)

    @callback
    def async_start(
        self, tab: str, kind: str, fields: dict, work: Callable[[Callable[[int, int], None]], Awaitable[dict]]
    ):
        """work takes what to report progress to, and returns the run's result. tab is the one that shows it."""
        loaded_entry(self._hass).runtime_data.require_idle()
        self.latest = {"id": uuid4().hex, "tab": tab, "kind": kind, "status": "running", **fields}
        self._tell()
        # Started eagerly, so that work keeps other runs out before another command is handled
        self._hass.async_create_background_task(
            self._async_run(self.latest["id"], work), f"{DOMAIN} {kind}", eager_start=True
        )

    async def _async_run(self, run_id: str, work: Callable[[Callable[[int, int], None]], Awaitable[dict]]):
        def change(**fields: Any):
            if self.latest["id"] == run_id:
                self.latest = self.latest | fields
                self._tell()

        try:
            result = await work(lambda hours_done, hours: change(progress={"hours_done": hours_done, "hours": hours}))
        except MissingInputsError as error:
            change(status="failed", error=str(error), missing_inputs=error.entity_ids)
        except HomeAssistantError as error:
            change(status="failed", error=str(error))
        except asyncio.CancelledError:
            change(status="failed", error="Home Assistant stopped before the run finished")
            raise
        except Exception:
            _LOGGER.exception("The page's run failed")
            change(status="failed", error="The run failed: Home Assistant's log has the details")
        else:
            change(status="done", result=result)

    def _tell(self):
        for listener in list(self._listeners):
            listener(self.latest)


async def async_set_up_page(hass: HomeAssistant):
    """Once for each start of Home Assistant, as neither can be taken back."""
    await hass.http.async_register_static_paths([StaticPathConfig(SCRIPT_URL, str(SCRIPT), cache_headers=True)])
    _register_commands(hass, PageRuns(hass))


async def async_show_page(hass: HomeAssistant, warning: str | None):
    """warning is shown above every tab."""
    # Browsers keep the script for a month, so a new version needs a new address
    version = await hass.async_add_executor_job(lambda: hashlib.sha256(SCRIPT.read_bytes()).hexdigest()[:12])
    await panel_custom.async_register_panel(
        hass, URL_PATH, "history-rewriter-page", sidebar_title="History Rewriter",
        sidebar_icon="mdi:chart-timeline-variant", module_url=f"{SCRIPT_URL}?{version}", require_admin=True,
        config={"warning": warning},
    )


@callback
def async_hide_page(hass: HomeAssistant):
    frontend.async_remove_panel(hass, URL_PATH)


def _register_commands(hass: HomeAssistant, page_runs: PageRuns):
    def command(name: str, fields: dict | None = None):
        """An administrator's command, whose handler's result or error is its reply."""
        def register(handler: Callable[[dict], Awaitable[Any]]):
            @websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/{name}"} | (fields or {}))
            @websocket_api.require_admin
            @websocket_api.async_response
            async def answer(_hass: HomeAssistant, connection: websocket_api.ActiveConnection, message: dict):
                try:
                    connection.send_result(message["id"], await handler(message))
                except (HomeAssistantError, BacktestError, yaml.YAMLError, OSError) as error:
                    connection.send_error(message["id"], "refused", str(error))

            websocket_api.async_register_command(hass, answer)

        return register

    @websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/subscribe"})
    @websocket_api.require_admin
    @callback
    def subscribe(_hass: HomeAssistant, connection: websocket_api.ActiveConnection, message: dict):
        connection.send_result(message["id"])
        connection.subscriptions[message["id"]] = page_runs.async_listen(
            lambda run: connection.send_message(websocket_api.event_message(message["id"], run))
        )

    websocket_api.async_register_command(hass, subscribe)

    @command("definition", {vol.Required("entity_id"): cv.entity_domain("sensor")})
    async def definition(message: dict) -> str:
        return await async_definition(message)

    async def async_definition(inputs: dict) -> str:
        """The one to try, or else the one saved now."""
        if "template" not in inputs:
            return await hass.async_add_executor_job(
                find_template, Path(hass.config.config_dir), inputs["entity_id"]
            )
        if not inputs["template"].strip():
            raise HomeAssistantError("The definition to try is empty")
        return inputs["template"]

    def start_rewrite(kind: str, inputs: dict, template: str):
        async def rewrite(on_progress: Callable[[int, int], None]) -> dict:
            replayed = {name: value for name, value in inputs.items() if name not in ("utility_meters", "energy_costs")}
            request = replay_request(hass, "rewrite", **replayed | {"template": template}) | {
                name: inputs.get(name, {}) for name in ("utility_meters", "energy_costs")
            }
            outcome, replay = await async_rewrite(hass, request, kind == "write", on_progress)
            return outcome | {name: replay[name] for name in ("summary", "charts", "unit")}

        page_runs.async_start("recalculate", kind, {"inputs": inputs, "definition": template}, rewrite)

    def start_remap(kind: str, inputs: dict):
        page_runs.async_start(
            "remap", kind, {"inputs": inputs},
            lambda _: async_remap(hass, **{"sums": []} | inputs, write=kind == "write"),
        )

    def latest_preview(run_id: str) -> dict:
        latest = page_runs.latest
        if latest is None or (latest["id"], latest["kind"], latest["status"]) != (run_id, "preview", "done"):
            raise HomeAssistantError("That preview is no longer the latest: preview again")
        return latest

    @command("preview", PREVIEW_SCHEMA)
    async def preview(message: dict):
        inputs = _inputs(message)
        start_rewrite("preview", inputs, await async_definition(inputs))

    @command("preview_remap", PREVIEW_REMAP_SCHEMA)
    async def preview_remap(message: dict):
        start_remap("preview", _inputs(message))

    @command("write", {vol.Required("preview"): str})
    async def write(message: dict):
        """Writes from the inputs of the latest preview, and the definition of a rewrite's."""
        if (remap := latest_preview(message["preview"]))["tab"] == "remap":
            start_remap("write", remap["inputs"])
            return
        definition = await async_definition(latest_preview(message["preview"])["inputs"])
        # Asked for again, as another preview may have been made meanwhile
        preview = latest_preview(message["preview"])
        if definition != preview["definition"]:
            raise HomeAssistantError("The sensor's definition has changed since the preview: preview again")
        start_rewrite("write", preview["inputs"], definition)

    @command("undo", {vol.Required("backup"): cv.string, vol.Optional("tab", default="backups"): vol.In(TABS)})
    async def undo(message: dict):
        name = message["backup"]
        page_runs.async_start(message["tab"], "undo", {"backup": name}, lambda _: async_undo(hass, name))

    @command("restore", {vol.Required("backup"): cv.string})
    async def restore(message: dict):
        name = message["backup"]
        page_runs.async_start("backups", "restore", {"backup": name}, lambda _: async_restore(hass, name))

    @command("export", PERIOD | {vol.Required("statistic_id"): cv.string})
    async def export(message: dict):
        page_runs.async_start("backups", "export", {}, lambda _: async_export(hass, **_inputs(message)))

    @command("backups", {vol.Required("count"): vol.All(int, vol.Range(min=1))})
    async def backups(message: dict) -> dict:
        return await async_newest_backups(hass, message["count"])


def _inputs(message: dict) -> dict:
    return {name: value for name, value in message.items() if name not in ("id", "type")}
