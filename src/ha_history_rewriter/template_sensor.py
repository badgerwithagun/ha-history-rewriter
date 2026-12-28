"""A template sensor as configured under `template:` in Home Assistant's YAML."""

import re
from dataclasses import dataclass, field

import yaml
from homeassistant.util import slugify

from .backtest_errors import TemplateFileError


SUPPORTED_TRIGGERS = ("state", "time", "time_pattern")
UNSUPPORTED_TRIGGER_OPTIONS = {"state": ("for", "attribute")}
"""Options that hourly statistics can't evaluate."""
TIME_OF_DAY = re.compile(r"([01]?\d|2[0-3]):[0-5]\d(:[0-5]\d)?")


@dataclass(frozen=True)
class TemplateSensor:
    entity_id: str
    state: str
    attributes: dict[str, str] = field(default_factory=dict)
    availability: str | None = None
    variables: dict = field(default_factory=dict)
    state_class: str | None = None
    triggers: list[dict] = field(default_factory=list)

    @property
    def is_trigger_based(self) -> bool:
        return bool(self.triggers)

    def trigger_entities(self) -> list[str]:
        return [entity_id for trigger in self.triggers for entity_id in trigger_entity_ids(trigger)]

    @property
    def has_sum(self) -> bool:
        return self.state_class in ("total", "total_increasing")

    def templates(self) -> list[str]:
        return [
            *(value for value in self.variables.values() if isinstance(value, str)),
            self.state,
            *self.attributes.values(),
            *([self.availability] if self.availability else []),
        ]


def load_template_sensor(template: str, entity_id: str | None = None) -> TemplateSensor:
    """The sensor with the given entity ID from the template file's YAML, which can be left out if it holds only one."""
    sections = yaml.safe_load(template)
    if isinstance(sections, dict):
        sections = [sections]
    candidates = [
        (section, sensor, _entity_id(sensor))
        for section in sections
        for sensor in _as_list(section.get("sensor", []))
    ]
    matching = [candidate for candidate in candidates if entity_id in (None, candidate[2])]
    if len(matching) != 1:
        found = ", ".join(candidate[2] for candidate in candidates)
        wanted = f"no sensor {entity_id}" if entity_id else "more than one sensor"
        raise TemplateFileError(f"The template file has {wanted}; it has {found}")
    section, sensor, entity_id = matching[0]
    return TemplateSensor(
        entity_id=entity_id,
        state=sensor["state"],
        attributes=sensor.get("attributes", {}),
        availability=sensor.get("availability"),
        variables=section.get("variables", {}) | sensor.get("variables", {}),
        state_class=sensor.get("state_class"),
        triggers=[_normalised_trigger(trigger) for trigger in _as_list(section.get("triggers", section.get("trigger", [])))],
    )


def _entity_id(sensor: dict) -> str:
    return sensor.get("default_entity_id") or f"sensor.{slugify(sensor['name'])}"


def trigger_entity_ids(trigger: dict) -> list[str]:
    return _as_list(trigger["entity_id"]) if trigger["trigger"] == "state" else []


def _normalised_trigger(trigger: dict) -> dict:
    """Triggers were once keyed by platform rather than trigger."""
    trigger = dict(trigger)
    trigger["trigger"] = trigger.pop("trigger", None) or trigger.pop("platform")
    if trigger["trigger"] not in SUPPORTED_TRIGGERS:
        raise TemplateFileError(
            f"Can't backtest a {trigger['trigger']} trigger: only {', '.join(SUPPORTED_TRIGGERS)} are supported"
        )
    for option in UNSUPPORTED_TRIGGER_OPTIONS.get(trigger["trigger"], ()):
        if option in trigger:
            raise TemplateFileError(
                f"Can't backtest a {trigger['trigger']} trigger with {option}: hourly statistics can't evaluate it"
            )
    if trigger["trigger"] == "time":
        for at in _as_list(trigger["at"]):
            if not (isinstance(at, str) and TIME_OF_DAY.fullmatch(at)):
                raise TemplateFileError(f"Can't backtest a time trigger at {at!r}: only a time of day is supported")
    return trigger


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]
