"""Replays a template sensor over a past period and compares it with its recorded statistics."""

import csv
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TextIO
from zoneinfo import ZoneInfo

from homeassistant.exceptions import TemplateError

from .reader import HistoryReader, StateChange, UnknownStatisticError
from .renderer import TemplateRenderer, entity_state, is_true
from .report import html_report
from .backtest_errors import BacktestError, FrozenVariablesError, MissingInputError, NoHoursToReplayError, SettingsError, TemplateFileError
from .settings import SettingsSection, load_settings, set_entities, settings_at
from .template_sensor import TemplateSensor, load_template_sensor, trigger_entity_ids

__all__ = [
    "BacktestError",
    "BacktestResult",
    "FrozenVariablesError",
    "MissingInputError",
    "NoHoursToReplayError",
    "SettingsError",
    "SettingsSection",
    "TemplateFileError",
    "backtest",
    "load_settings",
]

MEASUREMENT_FIELDS = ("mean", "min", "max")
SUM_FIELDS = ("state", "sum")
TOTAL_INCREASING_RESET_RATIO = 0.9
"""As in Home Assistant's recorder: a total_increasing sensor dropping below 90% of its last value was reset."""
SHORT_TERM_PERIOD = timedelta(minutes=5)
"""The recorder compiles 5-minute statistics from states, then hourly statistics from those."""

SAME_START_TOLERANCE = timedelta(seconds=5)
"""Inputs created together, e.g. by a restart, are first recorded moments apart."""


@dataclass(frozen=True)
class BacktestResult:
    comparison: list[dict]
    """Old and new for each hour, as the CSV gives them."""
    fields: tuple[str, ...]
    """The statistic's fields compared: mean, min and max, or state and sum."""
    summary: dict
    rows: dict[datetime, dict]
    """The new rows by hour, as the summary and the report give them."""
    timeline: list[tuple[datetime, float | None]] = field(default_factory=list)
    """The output at each render, in the hours replayed from recorded states: None where it had no number."""
    states_end: datetime | None = None
    """The end of the hours the timeline covers."""
    five_minute_rows: dict[datetime, dict] = field(default_factory=dict)
    """The new 5-minute rows of those hours, by start: each hour's last one meets its hourly row."""

    def write_csv(self, stream: TextIO):
        writer = csv.DictWriter(stream, fieldnames=_csv_fields(self.fields), lineterminator="\n")
        writer.writeheader()
        writer.writerows(self.comparison)

    def charts(self) -> dict[str, list[list]]:
        """For a measurement's mean, or a total's state and sum: each hour's start in seconds, old value and new one."""
        charted = [name for name in self.fields if name not in ("min", "max")]
        return {
            name: [
                [datetime.fromisoformat(row["start"]).timestamp(), row[f"old_{name}"], row[f"new_{name}"]]
                for row in self.comparison
            ]
            for name in charted
        }

    def html_report(self) -> str:
        """A chart of old and new, with the summary."""
        return html_report(self.comparison, self.summary, self.fields[0])


@dataclass(frozen=True)
class SumStart:
    """Where a new sum carries on from: the state and sum of the row before the period, if any."""

    previous_state: float | None
    total: float


def backtest(
    client: HistoryReader,
    template: str,
    period_start: datetime,
    period_end: datetime,
    settings: list[SettingsSection] | None = None,
    compare_with: str | None = None,
    sensor: str | None = None,
    statistics_only: bool = False,
    sum_start: SumStart | None = None,
    states_until: datetime | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> BacktestResult:
    """template is the YAML of the template file.
    settings holds entities at states, in place of their statistics or current state, for the hours each covers.

    The new values are compared with compare_with's statistics, by default the template's own entity's.
    sensor is the entity ID of the sensor to replay, needed if the file holds more than one.
    Hours with every input's recorded states, about the last 7 days, are replayed from them unless statistics_only.
    A new sum carries on from sum_start, by default from the old sum of its first hour, which suits a comparison.
    states_until, later than period_end, carries the replay from recorded states on past the period's last hour, for
    the 5-minute rows and timeline only, when that hour was replayed from states.
    on_progress takes the hours replayed so far and the hours there are, before each render.
    """
    sensor = load_template_sensor(template, sensor)
    statistic_id = compare_with or sensor.entity_id
    old_rows = _by_start(client.statistics_during_period(statistic_id, period_start, period_end))
    inputs = _Inputs(client, period_start, period_end, settings or [], max(period_end, states_until or period_end))
    time_zone = client.get_config()["time_zone"]
    with TemplateRenderer.open(time_zone) as renderer:
        replay = _Replay(renderer, sensor, inputs, ZoneInfo(time_zone), states_until, on_progress)
        new_rows = replay.run(period_start, statistics_only)
    if sensor.has_sum:
        if sum_start is None:
            first_old_row = old_rows.get(min(new_rows), {}) if new_rows else {}
            sum_start = SumStart(None, first_old_row.get("sum") or 0.0)
        _compile_sums(new_rows, sensor.state_class, sum_start.previous_state, sum_start.total)
    five_minute_rows = _compile_five_minutes(replay.timeline, replay.states_end, sensor, new_rows, sum_start)
    fields = SUM_FIELDS if sensor.has_sum else MEASUREMENT_FIELDS
    comparison = _compare(old_rows, new_rows, fields)
    summary = _summarise(statistic_id, old_rows, new_rows, comparison, fields[0])
    if sensor.has_sum:
        summary |= _sum_changes(old_rows, new_rows)
    held_inputs = inputs.held_inputs()
    summary |= {
        "input_coverage": inputs.coverage(),
        "held_inputs": held_inputs,
        "warnings": inputs.coverage_warnings()
        + _held_input_warnings(held_inputs)
        + _render_error_warnings(replay.render_errors),
        "render_errors": len(replay.render_errors),
        "setting_changes": inputs.setting_changes(),
    }
    return BacktestResult(
        comparison=comparison, fields=fields, summary=summary, rows=new_rows, timeline=replay.timeline,
        states_end=replay.states_end, five_minute_rows=five_minute_rows,
    )


class _Replay:
    """Steps through the hours in order, carrying `this` from one render to the next.

    Hours with every input's recorded states are rendered at each change and compiled as the recorder does; earlier
    hours render once each from hourly statistics.
    """

    def __init__(
        self, renderer: TemplateRenderer, sensor: TemplateSensor, inputs: "_Inputs", time_zone: ZoneInfo,
        states_until: datetime | None = None, on_progress: Callable[[int, int], None] | None = None,
    ):
        self._states_until = states_until
        self._on_progress = on_progress
        self._hours: list[datetime] = []
        self._renderer = renderer
        self._time_zone = time_zone
        self._sensor = sensor
        self._inputs = inputs
        self._this = entity_state(sensor.entity_id, "unknown")
        self._trigger: dict | None = None
        self._reads_clock = False
        self.render_errors: list[tuple[datetime, TemplateError]] = []
        self.timeline: list[tuple[datetime, float | None]] = []
        self.states_end: datetime | None = None

    def run(self, period_start: datetime, statistics_only: bool) -> dict[datetime, dict]:
        self._discover_inputs(period_start)
        if not statistics_only:
            self._inputs.load_history()
        if not self._sensor.is_trigger_based:
            self._check_variables_are_fixed(period_start)
        hours = self._inputs.hours()
        if not hours:
            raise NoHoursToReplayError(self._inputs.coverage())
        self._hours = hours
        statistics_hours = [hour for hour in hours if not self._inputs.has_states_for(hour)]
        new_rows = self._replay_statistics(statistics_hours)
        if state_hours := [hour for hour in hours if self._inputs.has_states_for(hour)]:
            new_rows |= self._replay_states(state_hours)
        return new_rows

    def _replay_states(self, hours: list[datetime]) -> dict[datetime, dict]:
        """Render at the first hour's start and at every change after it, then compile hours as the recorder does."""
        end = hours[-1] + timedelta(hours=1)
        if self._states_until and hours[-1] == self._inputs.period_hours()[-1]:
            end = max(end, self._states_until)
        if self._sensor.is_trigger_based:
            timeline = self._fire_triggers(hours[0], end)
        else:
            render_times = set(self._inputs.change_times(hours[0], end))
            if self._reads_clock:
                render_times |= set(_minutes(hours[0], end))
            timeline = [(at, self._render_at(at)) for at in [hours[0], *sorted(render_times - {hours[0]})]]
        self.timeline, self.states_end = timeline, end
        compile_hour = _sum_hour_from_states if self._sensor.has_sum else _compile_hour_from_states
        return {
            hour: row | {"source": "states"} for hour in hours if (row := compile_hour(timeline, hour)) is not None
        }

    def _fire_triggers(self, start: datetime, end: datetime) -> list[tuple[datetime, float | None]]:
        """Render at each change or clock time a trigger fires at; the output holds its value from before start."""
        timeline = [(start, _number(self._this.state))]
        clock_times = {
            index: set(_clock_fire_times(trigger, start, end, self._time_zone))
            for index, trigger in enumerate(self._sensor.triggers)
            if trigger["trigger"] != "state"
        }
        previous_states = self._inputs.states_at_moment(start)
        for at in sorted(set(self._inputs.change_times(start, end)).union(*clock_times.values())):
            states = self._inputs.states_at_moment(at)
            if (trigger_data := self._first_trigger_firing(at, previous_states, states, clock_times)) is not None:
                self._trigger = trigger_data
                timeline.append((at, self._render_at(at)))
            previous_states = states
        return timeline

    def _first_trigger_firing(
        self, at: datetime, previous_states: dict, states: dict, clock_times: dict[int, set[datetime]]
    ) -> dict | None:
        """A state trigger with no to, from, not_to or not_from also fires when only an entity's attributes change."""
        for index, trigger in enumerate(self._sensor.triggers):
            if trigger["trigger"] != "state":
                if at in clock_times[index]:
                    return _clock_trigger_data(index, trigger, at)
                continue
            filters_states = any(option in trigger for option in ("to", "from", "not_to", "not_from"))
            for entity_id in trigger_entity_ids(trigger):
                if not self._inputs.changed_at(entity_id, at):
                    continue
                from_value, to_value = previous_states.get(entity_id), states.get(entity_id)
                if (from_value != to_value or not filters_states) and _state_change_matches(trigger, from_value, to_value):
                    return _state_trigger_data(index, trigger, entity_id, from_value, to_value)
        return None

    def _render_at(self, at: datetime) -> float | None:
        """The output at a moment, None if unavailable or not a number, as the recorder leaves those out.

        A render that fails, e.g. on an input briefly unavailable, leaves the output unavailable, as in Home Assistant.
        """
        self._report_progress(at)
        try:
            variables = self._variables_with(
                self._inputs.states_at_moment(at), at, self._inputs.attributes_at_moment(at)
            )
            if self._sensor.availability and not is_true(self._render(self._sensor.availability, at, variables)):
                self._this = entity_state(self._sensor.entity_id, "unavailable")
                return None
            state = self._render(self._sensor.state, at, variables, parse_result=False)
            attributes = {
                name: self._render(template, at, variables) for name, template in self._sensor.attributes.items()
            }
        except TemplateError as error:
            self.render_errors.append((at, error))
            self._this = entity_state(self._sensor.entity_id, "unavailable")
            return None
        self._this = entity_state(self._sensor.entity_id, str(state), attributes)
        return _number(state)

    def _replay_statistics(self, hours: list[datetime]) -> dict[datetime, dict]:
        new_rows = {}
        previous_hour = None
        previous_row = None
        for hour in hours:
            self._report_progress(hour)
            at = hour
            if self._sensor.is_trigger_based:
                fired = self._fired_trigger(previous_hour, hour)
                previous_hour = hour
                if fired is None:
                    if previous_row is not None:
                        new_rows[hour] = _held_row(previous_row) | {"source": "statistics"}
                    continue
                self._trigger, at = fired
            previous_row = self._step(hour, at)
            if previous_row is not None:
                new_rows[hour] = previous_row | {"source": "statistics"}
        return new_rows

    def _report_progress(self, at: datetime):
        if self._on_progress:
            self._on_progress(bisect_right(self._hours, at) - 1, len(self._hours))

    def _fired_trigger(self, previous_hour: datetime | None, hour: datetime) -> tuple[dict, datetime] | None:
        """The first trigger that would have fired during the hour, and when.

        A state trigger fires at the start of the hour, and the first hour counts as a change.
        """
        for index, trigger in enumerate(self._sensor.triggers):
            if trigger["trigger"] == "state":
                for entity_id in trigger_entity_ids(trigger):
                    to_value = self._inputs.value(entity_id, hour)
                    from_value = None if previous_hour is None else self._inputs.value(entity_id, previous_hour)
                    if to_value != from_value and _state_change_matches(trigger, from_value, to_value):
                        return _state_trigger_data(index, trigger, entity_id, from_value, to_value), hour
            elif (fired_at := _clock_trigger_time(trigger, hour.astimezone(self._time_zone))) is not None:
                return _clock_trigger_data(index, trigger, fired_at), fired_at
        return None

    def _placeholder_triggers(self, at: datetime) -> list[dict | None]:
        """For discovery: each trigger as if it fired first, so every branch on the trigger is rendered."""
        if not self._sensor.is_trigger_based:
            return [None]
        first_states = self._inputs.first_states()
        return [
            _state_trigger_data(index, trigger, entity_id, None, first_states[entity_id])
            if trigger["trigger"] == "state"
            else _clock_trigger_data(index, trigger, at)
            for index, trigger in enumerate(self._sensor.triggers)
            for entity_id in (trigger_entity_ids(trigger) if trigger["trigger"] == "state" else [None])
        ]

    def _step(self, hour: datetime, at: datetime) -> dict | None:
        """Render the hour's row with the clock at `at`: the start of the hour, or when a clock trigger fired."""
        variables = self._variables_with_inputs_at(hour, "mean", at)
        if self._sensor.availability and not is_true(self._render(self._sensor.availability, at, variables)):
            self._this = entity_state(self._sensor.entity_id, "unavailable")
            return None
        renderings = {"mean": float(self._render(self._sensor.state, at, variables, parse_result=False))}
        attributes = {name: self._render(template, at, variables) for name, template in self._sensor.attributes.items()}
        if not self._sensor.has_sum:
            # Rendered before this hour's output becomes `this`: all three see the previous hour's
            for statistic_type in ("min", "max"):
                extreme_variables = self._variables_with_inputs_at(hour, statistic_type, at)
                renderings[statistic_type] = float(
                    self._render(self._sensor.state, at, extreme_variables, parse_result=False)
                )
        row = {"state": renderings["mean"]} if self._sensor.has_sum else _new_row(renderings)
        if self._sensor.state_class == "total_increasing" and (peaks := self._inputs.states_before_reset(hour)):
            peak = float(self._render(self._sensor.state, at, self._variables_with(peaks, at), parse_result=False))
            row["path"] = [peak]
        self._this = entity_state(self._sensor.entity_id, str(renderings["mean"]), attributes)
        return row

    def _variables_with_inputs_at(self, hour: datetime, statistic_type: str, at: datetime) -> dict:
        return self._variables_with(self._inputs.states_at(hour, statistic_type), at)

    def _variables_with(self, states: dict[str, str], at: datetime, attributes: dict[str, dict] | None = None) -> dict:
        self._renderer.set_states(states, attributes)
        variables = self._base_variables()
        for name, value in self._sensor.variables.items():
            variables[name] = self._render(value, at, variables) if isinstance(value, str) else value
        return variables

    def _render(self, template: str, at: datetime, variables: dict, parse_result: bool = True):
        return self._renderer.render(template, at, variables, parse_result=parse_result)

    def _discover_inputs(self, at: datetime):
        """Render until no new entities are referenced: a template can stop at the first entity it can't use."""
        for entity_id in self._sensor.trigger_entities():
            if entity_id not in self._inputs:
                self._inputs.add(entity_id)
        while True:
            self._renderer.set_states(self._inputs.first_states())
            referenced = set()
            with self._renderer.quietly():
                for trigger in self._placeholder_triggers(at):
                    self._trigger = trigger
                    variables = self._best_effort_variables(at)
                    for template in self._sensor.templates():
                        references = self._renderer.references(template, at, variables)
                        referenced |= references.entities
                        self._reads_clock |= references.reads_clock
            self._trigger = None
            new_entities = sorted(entity_id for entity_id in referenced if entity_id not in self._inputs)
            if not new_entities:
                if self._inputs.missing:
                    raise MissingInputError(sorted(self._inputs.missing))
                return
            for entity_id in new_entities:
                self._inputs.add(entity_id)

    def _check_variables_are_fixed(self, at: datetime):
        """A state-based entity's variables are rendered once, when Home Assistant sets it up, and then held."""
        self._renderer.set_states(self._inputs.first_states())
        variables = self._base_variables()
        reading = {}
        with self._renderer.quietly():
            for name, value in self._sensor.variables.items():
                if not isinstance(value, str):
                    variables[name] = value
                    continue
                references = self._renderer.references(value, at, variables)
                changing = sorted(entity_id for entity_id in references.entities if self._inputs.changes(entity_id))
                if references.reads_clock:
                    changing.append("the clock")
                if changing:
                    reading[name] = changing
                try:
                    variables[name] = self._render(value, at, variables)
                except TemplateError:
                    pass
        if reading:
            raise FrozenVariablesError(self._sensor.entity_id, reading)

    def _base_variables(self) -> dict:
        return {"this": self._this} | ({"trigger": self._trigger} if self._trigger is not None else {})

    def _best_effort_variables(self, at: datetime) -> dict:
        variables = self._base_variables()
        for name, value in self._sensor.variables.items():
            try:
                variables[name] = self._render(value, at, variables) if isinstance(value, str) else value
            except TemplateError:
                pass
        return variables


class _Inputs:
    """Where each entity the template reads gets its value: settings, hourly statistics, or its current state."""

    def __init__(
        self,
        client: HistoryReader,
        period_start: datetime,
        period_end: datetime,
        settings: list[SettingsSection],
        history_end: datetime | None = None,
    ):
        self._client = client
        self._period_start = period_start
        self._period_end = period_end
        self._history_end = history_end or period_end
        self._settings = settings
        self._current_states: dict[str, dict] | None = None
        self.hourly: dict[str, dict[datetime, dict]] = {}
        self.fixed: dict[str, str] = {}
        self.set: set[str] = set()
        self.missing: set[str] = set()
        self._sum_inputs: set[str] = set()
        self.history: dict[str, list[StateChange]] = {}
        self._loaded_at = datetime.now(timezone.utc)

    def __contains__(self, entity_id: str) -> bool:
        return any(entity_id in inputs for inputs in (self.hourly, self.fixed, self.set, self.missing))

    def add(self, entity_id: str):
        if entity_id in set_entities(self._settings):
            self._check_set_throughout(entity_id)
            self.set.add(entity_id)
            return
        try:
            metadata = self._client.get_statistics_metadata(entity_id)
        except UnknownStatisticError:
            if (state := self._current_state(entity_id)) is None:
                self.missing.add(entity_id)
            else:
                self.fixed[entity_id] = state
            return
        if metadata["has_sum"]:
            self._sum_inputs.add(entity_id)
        self.hourly[entity_id] = _by_start(
            self._client.statistics_during_period(entity_id, self._period_start, self._period_end)
        )

    def _current_state(self, entity_id: str) -> str | None:
        if self._current_states is None:
            self._current_states = self._client.get_states()
        return self._current_states.get(entity_id, {}).get("state")

    def load_history(self):
        """Recorded changes of the inputs with statistics or a current state, as far back as the recorder keeps them."""
        if entity_ids := sorted(set(self.hourly) | set(self.fixed)):
            self.history = self._client.history_during_period(entity_ids, self._period_start, self._history_end)
        self._loaded_at = datetime.now(timezone.utc)

    def _states_start(self) -> datetime | None:
        """The first hour from which every input with statistics has its recorded changes.

        An input with statistics but no recorded changes leaves every hour to statistics. Inputs without statistics
        don't limit the hours: before their first recorded change they hold its state. With only those, the hours
        start from the first change of any.
        """
        if not self.history or any(entity_id not in self.history for entity_id in self.hourly):
            return None
        if self.hourly:
            first_change = max(self.history[entity_id][0].at for entity_id in self.hourly)
        else:
            first_change = min(changes[0].at for changes in self.history.values())
        hour = first_change.replace(minute=0, second=0, microsecond=0)
        return hour if hour == first_change else hour + timedelta(hours=1)

    def has_states_for(self, hour: datetime) -> bool:
        """Whether the hour is replayed from recorded changes: complete, and after every input's history starts."""
        start = self._states_start()
        return start is not None and start <= hour and hour + timedelta(hours=1) <= self._loaded_at

    def hours(self) -> list[datetime]:
        """Hours for which every input with statistics has a row or its recorded changes.

        With no inputs with statistics, every hour of the period.
        """
        if not self.hourly:
            return [hour for hour in self.period_hours() if hour + timedelta(hours=1) <= self._loaded_at]
        with_statistics = set.intersection(*(set(rows) for rows in self.hourly.values()))
        with_states = {hour for hour in self.period_hours() if self.has_states_for(hour)}
        return sorted(with_statistics | with_states)

    def changed_at(self, entity_id: str, at: datetime) -> bool:
        changes = self.history.get(entity_id, [])
        index = bisect_left(changes, at, key=_change_time)
        return index < len(changes) and changes[index].at == at

    def change_times(self, start: datetime, end: datetime) -> list[datetime]:
        """When any input's recorded state, or a setting it takes, changed, after start and before end."""
        recorded = {
            change.at
            for entity_id, changes in self.history.items()
            if entity_id not in self.set
            for change in changes
            if start < change.at < end
        }
        boundaries = {
            boundary
            for section in self._settings
            if self.set & set(section.states)
            for boundary in (section.start, section.end)
            if boundary is not None and start < boundary < end
        }
        return sorted(recorded | boundaries)

    def attributes_at_moment(self, at: datetime) -> dict[str, dict]:
        return {
            entity_id: last.attributes
            for entity_id, changes in self.history.items()
            if entity_id not in self.set and (last := _recorded_change_at(changes, at)) is not None
        }

    def states_at_moment(self, at: datetime) -> dict[str, str]:
        recorded = {
            entity_id: last.state
            for entity_id, changes in self.history.items()
            if (last := _recorded_change_at(changes, at)) is not None
        }
        return self.fixed | recorded | self._settings_at(at)

    def changes(self, entity_id: str) -> bool:
        """Whether the entity's value can change over the replay. Hourly statistics are taken to."""
        if entity_id in self.hourly:
            return True
        if entity_id in self.set:
            return len({self._settings_at(hour)[entity_id] for hour in self.period_hours()}) > 1
        return len({change.state for change in self.history.get(entity_id, [])}) > 1

    def held_inputs(self) -> dict[str, dict]:
        """Inputs without statistics whose recorded changes start after the first hour replayed from them."""
        if (start := self._states_start()) is None:
            return {}
        return {
            entity_id: {"state": changes[0].state, "recorded_from": changes[0].at.isoformat()}
            for entity_id, changes in sorted(self.history.items())
            if entity_id not in self.hourly and entity_id not in self.set and changes[0].at > start
        }

    def period_hours(self) -> list[datetime]:
        hour = self._period_start.astimezone(timezone.utc)
        if hour != hour.replace(minute=0, second=0, microsecond=0):
            hour = hour.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        hours = []
        while hour < self._period_end:
            hours.append(hour)
            hour += timedelta(hours=1)
        return hours

    def coverage(self) -> dict[str, dict]:
        """For each input with statistics, its first and last hour, and how many of the period's hours it lacks."""
        period_hours = set(self.period_hours())
        return {
            entity_id: {
                "first_hour": min(rows).isoformat() if rows else None,
                "last_hour": max(rows).isoformat() if rows else None,
                "missing_hours": len(period_hours - set(rows)),
            }
            for entity_id, rows in sorted(self.hourly.items())
        }

    def coverage_warnings(self) -> list[str]:
        period_hour_count = len(self.period_hours())
        return [
            f"{entity_id} has no statistics for {coverage['missing_hours']} of the period's {period_hour_count} hours, "
            "which aren't replayed"
            for entity_id, coverage in self.coverage().items()
            if coverage["missing_hours"]
        ]

    def states_at(self, hour: datetime, statistic_type: str = "mean") -> dict[str, str]:
        """Inputs with a sum have no mean, min or max: their state is their value at the end of the hour."""
        return self.fixed | self._settings_at(hour) | {
            entity_id: str(rows[hour]["state" if entity_id in self._sum_inputs else statistic_type])
            for entity_id, rows in self.hourly.items()
        }

    def states_before_reset(self, hour: datetime) -> dict[str, str] | None:
        """The hour's states, with each sum input that reset during the hour at its value just before the reset.

        None if no sum input reset. Its sum rose by its rise to the peak plus its end state, counted from 0.
        """
        peaks = {}
        for entity_id in self._sum_inputs:
            rows = self.hourly[entity_id]
            previous = rows.get(hour - timedelta(hours=1))
            if previous is None:
                continue
            current = rows[hour]
            sum_change = current["sum"] - previous["sum"]
            state_change = current["state"] - previous["state"]
            if not math.isclose(sum_change, state_change, abs_tol=1e-9 * max(1.0, abs(current["sum"]))):
                peaks[entity_id] = str(previous["state"] + sum_change - current["state"])
        return self.states_at(hour) | peaks if peaks else None

    def _settings_at(self, hour: datetime) -> dict[str, str]:
        return {entity_id: state for entity_id, state in settings_at(self._settings, hour).items() if entity_id in self.set}

    def _check_set_throughout(self, entity_id: str):
        """An entity set for only some hours would otherwise silently take its statistics or state for the rest."""
        unset_hours = [hour for hour in self.period_hours() if entity_id not in settings_at(self._settings, hour)]
        if unset_hours:
            ranges = ", ".join(
                f"from {first.isoformat()} to {(last + timedelta(hours=1)).isoformat()}"
                for first, last in contiguous_ranges(unset_hours)
            )
            raise SettingsError(
                f"{entity_id} is not set {ranges}: settings for an entity must cover the whole period, "
                "e.g. with a section without from or until"
            )

    def setting_changes(self) -> list[dict]:
        """Each replayed hour at which a setting an input takes differs from the hour before."""
        changes = []
        previous = None
        for hour in self.hours():
            current = self._settings_at(hour)
            if previous is not None:
                changes += [
                    {"hour": hour.isoformat(), "entity_id": entity_id, "state": state}
                    for entity_id, state in sorted(current.items())
                    if previous.get(entity_id) != state
                ]
            previous = current
        return changes

    def value(self, entity_id: str, hour: datetime) -> str:
        return self.states_at(hour)[entity_id]

    def first_states(self) -> dict[str, str]:
        """For discovery. A missing entity reads as 0, so the templates carry on to the entities after it."""
        hours = self.hours()
        known = self.states_at(hours[0]) if hours else dict(self.fixed)
        return dict.fromkeys(self.missing, "0") | known


def _held_input_warnings(held_inputs: dict[str, dict]) -> list[str]:
    if not held_inputs:
        return []
    if len(held_inputs) == 1:
        [(entity_id, held)] = held_inputs.items()
        return [
            f"{entity_id} has recorded states only from {held['recorded_from']}, "
            f"and holds its first, {held['state']}, before then"
        ]
    starts = [datetime.fromisoformat(held["recorded_from"]) for held in held_inputs.values()]
    earliest, latest = min(starts), max(starts)
    recorded_from = earliest.isoformat(timespec="seconds")
    if latest - earliest > SAME_START_TOLERANCE:
        recorded_from = f"between {recorded_from} and {latest.isoformat(timespec='seconds')}"
    values = ", ".join(f"{entity_id} {held['state']}" for entity_id, held in held_inputs.items())
    return [
        f"{len(held_inputs)} inputs without statistics have recorded states only from {recorded_from}, "
        f"and hold their first state before then: {values}"
    ]


def _render_error_warnings(render_errors: list[tuple[datetime, TemplateError]]) -> list[str]:
    if not render_errors:
        return []
    first_at, first_error = render_errors[0]
    renders = "1 render" if len(render_errors) == 1 else f"{len(render_errors)} renders"
    return [f"{renders} failed and left the output unavailable, the first at {first_at.isoformat()}: {first_error}"]


def _minutes(start: datetime, end: datetime) -> list[datetime]:
    minute = start.replace(second=0, microsecond=0)
    minutes = []
    while minute < end:
        if minute > start:
            minutes.append(minute)
        minute += timedelta(minutes=1)
    return minutes


def _number(state) -> float | None:
    try:
        return float(state)
    except (TypeError, ValueError):
        return None


def _clock_fire_times(trigger: dict, start: datetime, end: datetime, time_zone: ZoneInfo) -> list[datetime]:
    """Every time a time or time_pattern trigger fires from start until end, in UTC."""
    fire_times = []
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour < end:
        local_hour = hour.astimezone(time_zone)
        if trigger["trigger"] == "time":
            if WEEKDAYS[local_hour.weekday()] in _as_list(trigger.get("weekday", list(WEEKDAYS))):
                fire_times += [
                    local_hour.replace(minute=minute, second=second)
                    for at_hour, minute, second in (_time_of_day(at) for at in _as_list(trigger["at"]))
                    if at_hour == local_hour.hour
                ]
        else:
            hours = trigger.get("hours")
            minutes = trigger.get("minutes", 0 if hours is not None else None)
            seconds = trigger.get("seconds", 0 if minutes is not None else None)
            if _pattern_matches(hours, local_hour.hour):
                fire_times += [
                    local_hour.replace(minute=minute, second=second)
                    for minute in range(60)
                    if _pattern_matches(minutes, minute)
                    for second in range(60)
                    if _pattern_matches(seconds, second)
                ]
        hour += timedelta(hours=1)
    return sorted(at.astimezone(timezone.utc) for at in fire_times if start <= at < end)


def _change_time(change: StateChange) -> datetime:
    return change.at


def _last_change_at(changes: list[StateChange], at: datetime) -> StateChange | None:
    index = bisect_right(changes, at, key=_change_time)
    return changes[index - 1] if index else None


def _recorded_change_at(changes: list[StateChange], at: datetime) -> StateChange | None:
    """The last change at or before the moment, or the first change if all are after it."""
    return _last_change_at(changes, at) or (changes[0] if changes else None)


def _entry_time(entry: tuple[datetime, float | None]) -> datetime:
    return entry[0]


def _sum_hour_from_states(
    timeline: list[tuple[datetime, float | None]], hour: datetime, length: timedelta = timedelta(hours=1)
) -> dict | None:
    """The hour's last number as its state, and the numbers before it in the hour as the path the sum follows."""
    first = bisect_left(timeline, hour, key=_entry_time)
    end = bisect_left(timeline, hour + length, key=_entry_time)
    state = next((value for _, value in reversed(timeline[:end]) if value is not None), None)
    if state is None:
        return None
    during = [value for _, value in timeline[first:end] if value is not None]
    return {"state": state, "path": during[:-1]}


def _compile_hour_from_states(timeline: list[tuple[datetime, float | None]], hour: datetime) -> dict | None:
    """As the recorder: an hour's mean is its 5-minute means' average, its min and max theirs.

    A 5-minute period carries in the last value from before it, and has no statistics if it has no number.
    """
    periods = []
    period_start = hour
    while period_start < hour + timedelta(hours=1):
        if (period := _compile_short_term(timeline, period_start, period_start + SHORT_TERM_PERIOD)) is not None:
            periods.append(period)
        period_start += SHORT_TERM_PERIOD
    if not periods:
        return None
    return {
        "mean": sum(period["mean"] for period in periods) / len(periods),
        "min": min(period["min"] for period in periods),
        "max": max(period["max"] for period in periods),
        "min_max_approximate": False,
    }


def _compile_short_term(timeline: list[tuple[datetime, float | None]], start: datetime, end: datetime) -> dict | None:
    first = bisect_left(timeline, start, key=_entry_time)
    values = timeline[max(first - 1, 0) : bisect_left(timeline, end, key=_entry_time)]
    numbers = [(max(at, start), value) for at, value in values if value is not None]
    if not numbers:
        return None
    weighted = sum(
        value * ((numbers[index + 1][0] if index + 1 < len(numbers) else end) - at).total_seconds()
        for index, (at, value) in enumerate(numbers)
    )
    return {
        "mean": weighted / (end - numbers[0][0]).total_seconds(),
        "min": min(value for _, value in numbers),
        "max": max(value for _, value in numbers),
    }


def _compile_five_minutes(
    timeline: list[tuple[datetime, float | None]],
    end: datetime | None,
    sensor: TemplateSensor,
    new_rows: dict[datetime, dict],
    sum_start: SumStart | None,
) -> dict[datetime, dict]:
    """The 5-minute rows of the hours replayed from states, as the recorder compiles them.

    A sum carries on from the hourly row before those hours and follows the same values, so each hour's last 5-minute
    sum is its hourly sum.
    """
    if not timeline:
        return {}
    starts = []
    start = timeline[0][0]
    while start < end:
        starts.append(start)
        start += SHORT_TERM_PERIOD
    if not sensor.has_sum:
        return {
            start: row for start in starts if (row := _compile_short_term(timeline, start, start + SHORT_TERM_PERIOD))
        }
    rows = {
        start: row for start in starts if (row := _sum_hour_from_states(timeline, start, SHORT_TERM_PERIOD))
    }
    earlier = [hour for hour in new_rows if hour < timeline[0][0]]
    if earlier:
        previous_state, total = new_rows[max(earlier)]["state"], new_rows[max(earlier)]["sum"]
    else:
        previous_state, total = sum_start.previous_state, sum_start.total
    _compile_sums(rows, sensor.state_class, previous_state, total)
    return rows


def contiguous_ranges(hours: list[datetime]) -> list[tuple[datetime, datetime]]:
    ranges = []
    for hour in hours:
        if ranges and hour - ranges[-1][1] == timedelta(hours=1):
            ranges[-1] = (ranges[-1][0], hour)
        else:
            ranges.append((hour, hour))
    return ranges


def _held_row(row: dict) -> dict:
    """An hour with no trigger keeps the previous hour's values, but not what happened during that hour."""
    return {name: value for name, value in row.items() if name != "path"}


def _state_trigger_data(index: int, trigger: dict, entity_id: str, from_value: str | None, to_value: str) -> dict:
    return {
        "platform": "state",
        "id": str(trigger.get("id", index)),
        "idx": str(index),
        "entity_id": entity_id,
        "from_state": None if from_value is None else entity_state(entity_id, from_value),
        "to_state": entity_state(entity_id, to_value),
    }


def _clock_trigger_data(index: int, trigger: dict, fired_at: datetime) -> dict:
    return {"platform": trigger["trigger"], "id": str(trigger.get("id", index)), "idx": str(index), "now": fired_at}


def _state_change_matches(trigger: dict, from_value: str | None, to_value: str) -> bool:
    """Whether a state trigger's to, from, not_to and not_from allow this change of hourly value."""

    def allowed(value, option):
        return option not in trigger or trigger[option] is None or value in _strings(trigger[option])

    def excluded(value, option):
        return option in trigger and value in _strings(trigger[option])

    return (
        allowed(to_value, "to")
        and allowed(from_value, "from")
        and not excluded(to_value, "not_to")
        and not excluded(from_value, "not_from")
    )


def _strings(value) -> list[str]:
    return [str(item) for item in (value if isinstance(value, list) else [value])]


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _clock_trigger_time(trigger: dict, local_hour: datetime) -> datetime | None:
    """When a time or time_pattern trigger first fires in the given local hour, if it does.

    Inputs are hourly, so a trigger that fires several times in an hour is rendered once, at its first firing.
    """
    if trigger["trigger"] == "time":
        if WEEKDAYS[local_hour.weekday()] not in _as_list(trigger.get("weekday", list(WEEKDAYS))):
            return None
        times = sorted(_time_of_day(at) for at in _as_list(trigger["at"]))
        for hour, minute, second in times:
            if hour == local_hour.hour:
                return local_hour.replace(minute=minute, second=second)
        return None
    # As Home Assistant does, a unit left out under a larger one given is 0
    hours = trigger.get("hours")
    minutes = trigger.get("minutes", 0 if hours is not None else None)
    seconds = trigger.get("seconds", 0 if minutes is not None else None)
    if not _pattern_matches(hours, local_hour.hour):
        return None
    return local_hour.replace(minute=_first_match(minutes), second=_first_match(seconds))


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _time_of_day(at: str) -> tuple[int, int, int]:
    hour, minute, second = (at.split(":") + ["0"])[:3]
    return int(hour), int(minute), int(second)


def _pattern_matches(pattern, value: int) -> bool:
    if pattern is None or pattern == "*":
        return True
    if isinstance(pattern, str) and pattern.startswith("/"):
        return value % int(pattern[1:]) == 0
    return value == int(pattern)


def _first_match(pattern) -> int:
    """The first minute or second that a time pattern matches: every pattern but a number matches 0."""
    return int(pattern) if pattern is not None and pattern != "*" and not str(pattern).startswith("/") else 0


def _new_row(renderings: dict[str, float]) -> dict:
    """Min and max are exact only if the template rises or falls with every input across the hour."""
    at_extremes = sorted((renderings["min"], renderings["max"]))
    return {
        "mean": renderings["mean"],
        "min": min(renderings.values()),
        "max": max(renderings.values()),
        "min_max_approximate": not at_extremes[0] <= renderings["mean"] <= at_extremes[1],
    }


def _compile_sums(
    new_rows: dict[datetime, dict], state_class: str, previous_state: float | None, total: float
):
    """Accumulate the sum as the recorder would, from a previous row's state and sum.

    Without a previous state, the first hour's sum is total. A row's path holds the values it passed through during
    the hour before its state, such as its value before an input reset: the sum follows them, then on to the state.
    """
    for hour in sorted(new_rows):
        row = new_rows[hour]
        reset = False
        if previous_state is not None:
            for value in row.get("path", []) + [row["state"]]:
                if state_class == "total_increasing" and value < TOTAL_INCREASING_RESET_RATIO * previous_state:
                    total += value
                    reset = True
                else:
                    total += value - previous_state
                previous_state = value
        row["sum"] = total
        row["reset"] = reset
        previous_state = row["state"]


def _sum_changes(old_rows: dict[datetime, dict], new_rows: dict[datetime, dict]) -> dict:
    def change(rows):
        sums = [rows[hour]["sum"] for hour in sorted(rows) if rows[hour].get("sum") is not None]
        return sums[-1] - sums[0] if sums else None

    old_change, new_change = change(old_rows), change(new_rows)
    return {
        "old_sum_change": old_change,
        "new_sum_change": new_change,
        "sum_change_difference": None if None in (old_change, new_change) else new_change - old_change,
        "new_reset_hours": [hour.isoformat() for hour in sorted(new_rows) if new_rows[hour]["reset"]],
    }


def _compare(old_rows: dict[datetime, dict], new_rows: dict[datetime, dict], fields: tuple[str, ...]) -> list[dict]:
    comparison = []
    for hour in sorted(set(old_rows) | set(new_rows)):
        row = {"start": hour.isoformat()}
        row |= {f"old_{field}": old_rows.get(hour, {}).get(field) for field in fields}
        row |= {f"new_{field}": new_rows.get(hour, {}).get(field) for field in fields}
        if fields == MEASUREMENT_FIELDS:
            row["min_max_approximate"] = new_rows.get(hour, {}).get("min_max_approximate")
        else:
            row["new_reset"] = new_rows.get(hour, {}).get("reset")
        row["source"] = new_rows.get(hour, {}).get("source")
        comparison.append(row)
    return comparison


def _csv_fields(fields: tuple[str, ...]) -> list[str]:
    extra = ["min_max_approximate"] if fields == MEASUREMENT_FIELDS else ["new_reset"]
    extra.append("source")
    return ["start", *(f"old_{field}" for field in fields), *(f"new_{field}" for field in fields), *extra]


def _summarise(statistic_id: str, old_rows: dict, new_rows: dict, comparison: list[dict], field: str) -> dict:
    differences = [
        abs(row[f"new_{field}"] - row[f"old_{field}"])
        for row in comparison
        if row[f"new_{field}"] is not None and row[f"old_{field}"] is not None
    ]
    return {
        "statistic_id": statistic_id,
        "compared_hours": len(differences),
        "hours_only_in_old": len(set(old_rows) - set(new_rows)),
        "hours_only_in_new": len(set(new_rows) - set(old_rows)),
        "max_absolute_difference": max(differences, default=None),
        "hours_from_statistics": sum(row["source"] == "statistics" for row in new_rows.values()),
        "hours_from_states": sum(row["source"] == "states" for row in new_rows.values()),
    }


def _by_start(rows: list[dict]) -> dict[datetime, dict]:
    return {datetime.fromtimestamp(row["start"] / 1000, timezone.utc): row for row in rows}
