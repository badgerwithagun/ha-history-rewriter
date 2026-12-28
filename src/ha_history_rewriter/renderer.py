"""Renders templates with Home Assistant's own engine, in a bare HomeAssistant with no integrations."""

import asyncio
import logging
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from unittest.mock import patch

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.template import Template, result_as_boolean
from homeassistant.util import dt as dt_util


class TemplateRenderer:
    """Owns its event loop and clock: nothing live shares them, so freezing time is safe."""

    def __init__(self, time_zone: str):
        self._loop = asyncio.new_event_loop()
        self._config_directory = tempfile.TemporaryDirectory()
        self._hass = self._loop.run_until_complete(self._create_home_assistant(time_zone))
        self._templates: dict[str, Template] = {}

    async def _create_home_assistant(self, time_zone: str) -> HomeAssistant:
        hass = HomeAssistant(self._config_directory.name)
        await hass.config.async_set_time_zone(time_zone)
        return hass

    @classmethod
    @contextmanager
    def open(cls, time_zone: str):
        renderer = cls(time_zone)
        try:
            yield renderer
        finally:
            renderer.close()

    def close(self):
        self._loop.close()
        self._config_directory.cleanup()

    @staticmethod
    @contextmanager
    def quietly():
        """Hide Home Assistant's template warnings, e.g. while some inputs are still undefined."""
        template_logger = logging.getLogger("homeassistant.helpers.template")
        level = template_logger.level
        template_logger.setLevel(logging.ERROR)
        try:
            yield
        finally:
            template_logger.setLevel(level)

    def _template(self, source: str) -> Template:
        """Compiled once per source, as Home Assistant keeps a template entity's templates."""
        if source not in self._templates:
            self._templates[source] = Template(source, self._hass)
        return self._templates[source]

    def set_states(self, states: dict[str, str], attributes: dict[str, dict] | None = None):
        for entity_id, state in states.items():
            self._hass.states.async_set(entity_id, state, (attributes or {}).get(entity_id))

    def render(self, template: str, at: datetime, variables: dict, parse_result: bool = False):
        """parse_result turns the output into a native type, as Home Assistant does for attributes."""
        with _frozen_clock(at):
            return self._loop.run_until_complete(self._render(template, variables, parse_result))

    async def _render(self, template: str, variables: dict, parse_result: bool):
        return self._template(template).async_render(variables, parse_result=parse_result)

    def references(self, template: str, at: datetime, variables: dict) -> "References":
        with _frozen_clock(at):
            return self._loop.run_until_complete(self._references(template, variables))

    async def _references(self, template: str, variables: dict) -> "References":
        render_info = self._template(template).async_render_to_info(variables)
        return References(set(render_info.entities), render_info.has_time)


@dataclass(frozen=True)
class References:
    """What a render read: the entities, and whether the clock, which re-renders the template every minute."""

    entities: set[str]
    reads_clock: bool


def is_true(rendered) -> bool:
    """How Home Assistant reads an availability template's result."""
    return result_as_boolean(rendered)


def entity_state(entity_id: str, state: str, attributes: dict | None = None) -> State:
    """The State object templates see as `this`."""
    return State(entity_id, state, attributes or {})


@contextmanager
def _frozen_clock(at: datetime):
    def frozen_now(time_zone=None):
        return at.astimezone(time_zone or dt_util.get_default_time_zone())

    with patch.object(dt_util, "utcnow", lambda: at.astimezone(dt_util.UTC)), patch.object(dt_util, "now", frozen_now):
        yield
