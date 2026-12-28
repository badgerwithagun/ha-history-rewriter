"""States to hold entities at during a backtest, in place of their statistics or current state."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone, tzinfo

import yaml

from .backtest_errors import SettingsError


@dataclass(frozen=True)
class SettingsSection:
    """States held from start (inclusive) until end (exclusive); either open-ended when None."""

    states: dict[str, str] = field(default_factory=dict)
    start: datetime | None = None
    end: datetime | None = None

    def applies_at(self, hour: datetime) -> bool:
        return (self.start is None or self.start <= hour) and (self.end is None or hour < self.end)


def load_settings(text: str) -> list[SettingsSection]:
    """parse_settings of YAML, with times in UTC unless they carry an offset."""
    return parse_settings(yaml.safe_load(text))


def parse_settings(content, time_zone: tzinfo = timezone.utc) -> list[SettingsSection]:
    """A mapping of entity ID to state, or a list of such mappings with optional from and until.

    Times without an offset are in time_zone. Later sections override earlier ones for the hours they cover.
    """
    content = content or {}
    if isinstance(content, dict):
        return [_section(content, time_zone)]
    if isinstance(content, list):
        return [_section(section, time_zone) for section in content]
    raise SettingsError("A settings file must hold a mapping of entity ID to state, or a list of them")


def _section(section, time_zone: tzinfo) -> SettingsSection:
    if not isinstance(section, dict):
        raise SettingsError(f"A settings section must be a mapping of entity ID to state, not {section!r}")
    states = dict(section)
    start = _utc_time(states.pop("from", None), "from", time_zone)
    end = _utc_time(states.pop("until", None), "until", time_zone)
    if start is not None and end is not None and not start < end:
        raise SettingsError(f"A settings section's from must be before its until, not {start} and {end}")
    for key in states:
        if "." not in str(key):
            raise SettingsError(f"{key!r} in a settings section is neither from, until nor an entity ID")
    return SettingsSection({entity_id: _as_state(value) for entity_id, value in states.items()}, start, end)


def _utc_time(value, name: str, time_zone: tzinfo) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time())
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            raise SettingsError(f"A settings section's {name} must be an ISO-8601 time, not {value!r}") from None
    parsed = (parsed if parsed.tzinfo else parsed.replace(tzinfo=time_zone)).astimezone(timezone.utc)
    if parsed != parsed.replace(minute=0, second=0, microsecond=0):
        raise SettingsError(f"A settings section's {name} must be on the hour, as the replay steps hourly, not {parsed}")
    return parsed


def _as_state(value) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def settings_at(sections: list[SettingsSection], hour: datetime) -> dict[str, str]:
    states = {}
    for section in sections:
        if section.applies_at(hour):
            states |= section.states
    return states


def set_entities(sections: list[SettingsSection]) -> set[str]:
    return {entity_id for section in sections for entity_id in section.states}
