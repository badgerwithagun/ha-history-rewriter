import csv
import io
import logging
import re
import tempfile
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fake_home_assistant import FakeHomeAssistant
from ha_history_rewriter import HomeAssistantClient
from ha_history_rewriter.backtest import (
    FrozenVariablesError,
    MissingInputError,
    NoHoursToReplayError,
    SettingsError,
    SettingsSection,
    TemplateFileError,
    _clock_fire_times,
    backtest,
    load_settings,
)


def utc(*arguments):
    return datetime(*arguments, tzinfo=timezone.utc)


def measurement(statistic_id, unit):
    return {
        "statistic_id": statistic_id,
        "source": "recorder",
        "name": None,
        "unit_of_measurement": unit,
        "mean_type": 1,
        "has_sum": False,
    }


def hourly(*means, first_hour="2026-11-27T09:00:00+00:00"):
    first = datetime.fromisoformat(first_hour)
    return [
        {"start": (first + timedelta(hours=index)).isoformat(), "mean": mean, "min": mean, "max": mean}
        for index, mean in enumerate(means)
        if mean is not None
    ]


def template_yaml(yaml_text):
    return textwrap.dedent(yaml_text)


def read_csv(result):
    report = io.StringIO()
    result.write_csv(report)
    return list(csv.DictReader(io.StringIO(report.getvalue())))


def run_backtest(home_assistant, tmp_path, yaml_text, period_start, period_end, **options):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        return backtest(
            client, template_yaml(yaml_text), period_start, period_end, **options
        )


def test_backtest_compares_the_rendered_template_with_the_recorded_statistic_hour_by_hour(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(512.0, 513.0, 520.0))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Distance millimetres
              unit_of_measurement: mm
              state_class: measurement
              state: "{{ states('sensor.distance') | float * 1000 }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    rows = read_csv(result)
    assert [(row["start"], float(row["old_mean"]), float(row["new_mean"])) for row in rows] == [
        ("2026-11-27T09:00:00+00:00", 512.0, 512.0),
        ("2026-11-27T10:00:00+00:00", 513.0, 514.0),
        ("2026-11-27T11:00:00+00:00", 520.0, 520.0),
    ]
    assert result.summary["statistic_id"] == "sensor.distance_millimetres"
    assert result.summary["max_absolute_difference"] == pytest.approx(1.0)


SCALED_DISTANCE = """
- sensor:
    - name: Distance scaled
      state_class: measurement
      state: "{{ states('sensor.distance') | float * states('input_number.scale') | float }}"
"""


def test_entities_without_statistics_take_their_current_value(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.6))
    home_assistant.set_state("input_number.scale", "1000.0", {"unit_of_measurement": "x"})

    result = run_backtest(home_assistant, tmp_path, SCALED_DISTANCE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 11))

    assert [float(row["new_mean"]) for row in read_csv(result)] == [500.0, 600.0]


def test_settings_override_an_entity_for_the_whole_backtest(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.6))
    home_assistant.set_state("input_number.scale", "1000.0")

    result = run_backtest(
        home_assistant, tmp_path, SCALED_DISTANCE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 11),
        settings=[SettingsSection({"input_number.scale": "100"})],
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [50.0, 60.0]


def test_hours_missing_an_input_statistic_have_no_new_value(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, None, 0.7))
    home_assistant.set_state("input_number.scale", "1000.0")
    home_assistant.add_statistic(measurement("sensor.distance_scaled", "mm"), hourly(500.0, 600.0, 700.0))

    result = run_backtest(home_assistant, tmp_path, SCALED_DISTANCE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12))

    assert [row["new_mean"] for row in read_csv(result)] == ["500.0", "", "700.0"]
    assert result.summary["compared_hours"] == 2
    assert result.summary["hours_only_in_old"] == 1
    assert result.summary["hours_only_in_new"] == 0


def test_now_is_each_hour_in_home_assistants_time_zone():
    with FakeHomeAssistant(time_zone="Europe/Berlin") as home_assistant, tempfile.TemporaryDirectory() as directory:
        home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.6))

        result = run_backtest(
            home_assistant,
            Path(directory),
            """
            - sensor:
                - name: Local hour
                  state: "{{ states('sensor.distance') | float(0) * 0 + now().hour + now().minute / 60 }}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 11),
        )

        assert [float(row["new_mean"]) for row in read_csv(result)] == [10.0, 11.0]


def test_new_min_and_max_come_from_rendering_at_the_inputs_min_and_max(home_assistant, tmp_path):
    home_assistant.add_statistic(
        measurement("sensor.distance", "m"),
        [
            {"start": "2026-11-27T09:00:00+00:00", "mean": 0.5, "min": 0.25, "max": 0.75},
            {"start": "2026-11-27T10:00:00+00:00", "mean": 0.5, "min": 0.125, "max": 0.875},
        ],
    )
    home_assistant.add_statistic(
        measurement("sensor.level", "kWh"),
        [{"start": "2026-11-27T09:00:00+00:00", "mean": 500.0, "min": 300.0, "max": 600.0}],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Level
              state: "{{ 1000 - states('sensor.distance') | float * 1000 }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 11),
    )

    rows = read_csv(result)
    assert [(row["old_min"], row["new_min"], row["old_max"], row["new_max"], row["min_max_approximate"])
            for row in rows] == [
        ("300.0", "250.0", "600.0", "750.0", "False"),
        ("", "125.0", "", "875.0", "False"),
    ]


def test_min_and_max_are_marked_approximate_when_the_template_is_not_monotonic(home_assistant, tmp_path):
    home_assistant.add_statistic(
        measurement("sensor.distance", "m"),
        [{"start": "2026-11-27T09:00:00+00:00", "mean": 0.5, "min": 0.25, "max": 0.75}],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Distance from middle
              state: "{{ (states('sensor.distance') | float - 0.5) | abs }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 10),
    )

    [row] = read_csv(result)
    assert (row["new_mean"], row["new_min"], row["new_max"], row["min_max_approximate"]) == (
        "0.0", "0.0", "0.25", "True"
    )


def test_this_state_is_the_previous_hours_output(home_assistant, tmp_path):
    home_assistant.add_statistic(
        measurement("sensor.distance", "m"),
        [
            {"start": "2026-11-27T09:00:00+00:00", "mean": 0.5, "min": 0.5, "max": 0.9},
            {"start": "2026-11-27T10:00:00+00:00", "mean": 0.7, "min": 0.6, "max": 0.8},
            {"start": "2026-11-27T11:00:00+00:00", "mean": 0.6, "min": 0.6, "max": 0.6},
        ],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Highest distance
              state: "{{ [this.state | float(0), states('sensor.distance') | float] | max }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [0.5, 0.7, 0.7]


def test_this_attributes_are_the_previous_hours_rendered_attributes(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.25, 0.75))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Rise above low mark
              state: >
                {% set distance = states('sensor.distance') | float %}
                {{ distance - this.attributes.get('low_mark', distance) }}
              attributes:
                low_mark: "{{ [this.attributes.get('low_mark', 9), states('sensor.distance') | float] | min }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [0.0, -0.25, 0.5]


def test_hours_when_the_sensor_is_unavailable_have_no_new_value(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 1.5, 0.75))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Distance in range
              availability: "{{ states('sensor.distance') | float < 1 }}"
              state: "{{ states('sensor.distance') }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    assert [row["new_mean"] for row in read_csv(result)] == ["0.5", "0.75"]


def test_section_and_entity_variables_are_available_to_the_templates(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.6))
    home_assistant.set_state("input_number.scale", "1000")

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - variables:
            scale: "{{ states('input_number.scale') | float }}"
          sensor:
            - name: Distance scaled
              variables:
                offset: 1
                scaled_offset: "{{ offset * scale }}"
              state: "{{ states('sensor.distance') | float * scale + scaled_offset }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 11),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [1500.0, 1600.0]


def test_compare_with_names_another_statistic_to_compare_against(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5))
    home_assistant.set_state("input_number.scale", "1000")
    home_assistant.add_statistic(measurement("sensor.distance_from_device", "mm"), hourly(499.0))

    result = run_backtest(
        home_assistant, tmp_path, SCALED_DISTANCE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 10),
        compare_with="sensor.distance_from_device",
    )

    [row] = read_csv(result)
    assert (row["old_mean"], row["new_mean"]) == ("499.0", "500.0")
    assert result.summary["statistic_id"] == "sensor.distance_from_device"


def total(statistic_id, unit):
    return {
        "statistic_id": statistic_id,
        "source": "recorder",
        "name": None,
        "unit_of_measurement": unit,
        "mean_type": 0,
        "has_sum": True,
    }


def hourly_totals(*state_and_sum, first_hour="2026-11-27T09:00:00+00:00"):
    first = datetime.fromisoformat(first_hour)
    return [
        {"start": (first + timedelta(hours=index)).isoformat(), "state": state, "sum": sum_}
        for index, (state, sum_) in enumerate(state_and_sum)
    ]


def test_total_increasing_sensors_compare_state_and_sum_with_resets_counted_from_zero(home_assistant, tmp_path):
    home_assistant.add_statistic(
        total("sensor.energy_wh", "Wh"), hourly_totals((1000.0, 0.0), (1500.0, 500.0), (200.0, 700.0), (700.0, 1200.0))
    )
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"), hourly_totals((1.0, 10.0), (1.5, 10.5), (0.2, 10.7), (0.7, 11.3))
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Energy kWh
              state_class: total_increasing
              unit_of_measurement: kWh
              state: "{{ states('sensor.energy_wh') | float / 1000 }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 13),
    )

    rows = read_csv(result)
    assert [(row["old_state"], row["new_state"], row["old_sum"], row["new_sum"]) for row in rows] == [
        ("1.0", "1.0", "10.0", "10.0"),
        ("1.5", "1.5", "10.5", "10.5"),
        ("0.2", "0.2", "10.7", "10.7"),
        ("0.7", "0.7", "11.3", "11.2"),
    ]
    assert result.summary["old_sum_change"] == pytest.approx(1.3)
    assert result.summary["new_sum_change"] == pytest.approx(1.2)


def test_a_state_trigger_fires_only_in_hours_when_its_entity_changed(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.5, 0.75))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: state
              entity_id: sensor.distance
          sensor:
            - name: Distance when it last changed
              state: "{{ trigger.to_state.state | float * 100 + now().hour }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [59.0, 59.0, 86.0]


def test_time_triggers_fire_in_the_local_hours_they_match(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.6, 0.7, 0.8, 0.9))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: time_pattern
              hours: "/3"
              minutes: 15
            - trigger: time
              at: "11:30:00"
          sensor:
            - name: Sampled distance
              state: "{{ states('sensor.distance') }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 14),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [0.5, 0.5, 0.7, 0.8, 0.8]


def test_a_trigger_the_backtest_cannot_emulate_is_refused(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5))

    with pytest.raises(TemplateFileError, match="numeric_state"):
        run_backtest(
            home_assistant,
            tmp_path,
            """
            - triggers:
                - trigger: numeric_state
                  entity_id: sensor.distance
                  above: 0.4
              sensor:
                - name: Distance above
                  state: "{{ states('sensor.distance') }}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 10),
        )


TWO_SENSORS = """
- sensor:
    - name: Distance millimetres
      state: "{{ states('sensor.distance') | float * 1000 }}"
- sensor:
    - name: Distance centimetres
      state: "{{ states('sensor.distance') | float * 100 }}"
    - name: Distance decimetres
      default_entity_id: sensor.decimetres
      state: "{{ states('sensor.distance') | float * 10 }}"
"""


def test_sensor_picks_one_sensor_from_a_file_of_many(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5))

    result = run_backtest(
        home_assistant, tmp_path, TWO_SENSORS, utc(2026, 11, 27, 9), utc(2026, 11, 27, 10),
        sensor="sensor.decimetres",
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [5.0]


def test_a_file_of_many_sensors_needs_one_picked(home_assistant, tmp_path):
    with pytest.raises(TemplateFileError, match="sensor.distance_millimetres, sensor.distance_centimetres"):
        run_backtest(home_assistant, tmp_path, TWO_SENSORS, utc(2026, 11, 27, 9), utc(2026, 11, 27, 10))


def test_the_report_charts_old_and_new_and_shows_the_summary(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.6, 0.7))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(500.0, 610.0))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Distance millimetres
              state: "{{ states('sensor.distance') | float * 1000 }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    report = result.html_report()
    assert "sensor.distance_millimetres" in report
    assert report.count("<svg") == 1
    old_line = re.search(r'<polyline class="old" points="([^"]*)"', report).group(1)
    new_line = re.search(r'<polyline class="new" points="([^"]*)"', report).group(1)
    assert (len(old_line.split()), len(new_line.split())) == (2, 3)
    assert re.search(r"Max absolute difference</th>\s*<td>10(\.0+)?</td>", report)


def test_every_entity_with_no_statistics_setting_or_state_is_named_in_one_error(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5))

    with pytest.raises(MissingInputError) as error:
        run_backtest(
            home_assistant,
            tmp_path,
            """
            - sensor:
                - name: Scaled distance
                  state: >
                    {{ states('sensor.distance') | float * states('input_number.scale') | float
                       + (1 if is_state('input_boolean.add_one', 'on') else 0) }}
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 10),
        )

    assert error.value.entity_ids == ["input_boolean.add_one", "input_number.scale"]
    assert "--set" in str(error.value)


def test_min_and_max_renders_see_the_previous_hours_output_as_this(home_assistant, tmp_path):
    home_assistant.add_statistic(
        measurement("sensor.distance", "m"),
        [
            {"start": "2026-11-27T09:00:00+00:00", "mean": 0.5, "min": 0.25, "max": 0.75},
            {"start": "2026-11-27T10:00:00+00:00", "mean": 1.0, "min": 0.5, "max": 1.5},
        ],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Running total
              state: "{{ states('sensor.distance') | float + this.state | float(0) }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 11),
    )

    assert [(float(row["new_mean"]), float(row["new_min"]), float(row["new_max"])) for row in read_csv(result)] == [
        (0.5, 0.25, 0.75),
        (1.5, 1.0, 2.0),
    ]


def test_each_state_trigger_fires_for_its_own_entities(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.first", "x"), hourly(1.0, 1.0, 1.0))
    home_assistant.add_statistic(measurement("sensor.second", "x"), hourly(2.0, 3.0, 3.0))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: state
              entity_id: sensor.first
            - trigger: state
              entity_id: sensor.second
              id: second_changed
          sensor:
            - name: Which trigger fired
              state: >
                {{ (100 if trigger.id == 'second_changed' else 0) + trigger.idx | int * 10
                   + trigger.to_state.state | float }}
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [1.0, 113.0, 113.0]


def test_state_trigger_to_and_from_filter_the_changes_that_fire_it(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.mode", "x"), hourly(1.0, 2.0, 1.0, 2.0, 3.0, 2.0))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: state
              entity_id: sensor.mode
              to: "2.0"
              not_from: ["3.0"]
          sensor:
            - name: Hour it last became two
              state: "{{ now().hour }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 15),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [10.0, 10.0, 12.0, 12.0, 12.0]


@pytest.mark.parametrize("option", ["for: '00:05:00'", "attribute: battery"])
def test_state_trigger_options_hourly_statistics_cannot_evaluate_are_refused(home_assistant, tmp_path, option):
    home_assistant.add_statistic(measurement("sensor.mode", "x"), hourly(1.0))

    with pytest.raises(TemplateFileError, match=option.split(":")[0]):
        run_backtest(
            home_assistant,
            tmp_path,
            f"""
            - triggers:
                - trigger: state
                  entity_id: sensor.mode
                  {option}
              sensor:
                - name: Mode
                  state: "{{{{ states('sensor.mode') }}}}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 10),
        )


@pytest.mark.parametrize("trigger, fired_at", [
    # The hours run from 14:30 to 15:30 and 15:30 to 16:30 in India
    ('{trigger: time, at: ["15:15", "16:15"]}', [1515, 1615]),
    ('{trigger: time_pattern, minutes: 15}', [1515, 1615]),
    ('{trigger: time_pattern, minutes: "/20"}', [1440, 1540]),
])
def test_triggers_fire_in_hours_that_start_at_half_past_in_the_time_zone(tmp_path, trigger, fired_at):
    with FakeHomeAssistant(time_zone="Asia/Kolkata") as home_assistant:
        home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.5))
        result = run_backtest(
            home_assistant, tmp_path,
            f"""
            - triggers: [{trigger}]
              sensor:
                - name: When it last fired
                  state: >
                    {{{{ states('sensor.distance') | float(0) * 0 + now().hour * 100 + now().minute }}}}
            """,
            utc(2026, 11, 27, 9), utc(2026, 11, 27, 11),
        )
    assert [float(row["new_mean"]) for row in read_csv(result)] == fired_at


def test_triggers_fire_in_order_where_the_clock_goes_back_half_an_hour():
    # At 15:00 UTC, 02:00 in summer time becomes 01:30
    fire_times = _clock_fire_times(
        {"trigger": "time_pattern", "minutes": "/15"},
        utc(2026, 4, 4, 14), utc(2026, 4, 4, 17), ZoneInfo("Australia/Lord_Howe"),
    )
    assert [at.astimezone(timezone.utc) for at in fire_times] == [
        utc(2026, 4, 4, hour, minute) for hour in (14, 15, 16) for minute in (0, 15, 30, 45)
    ]


def test_time_triggers_fire_at_each_listed_time_and_render_at_that_minute(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.5, 0.5, 0.5))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: time
              at: ["10:30", "12:15:20"]
          sensor:
            - name: When it last fired
              state: >
                {{ states('sensor.distance') | float(0) * 0
                   + now().hour * 10000 + now().minute * 100 + now().second
                   + (0.5 if trigger.now == now() else 0) }}
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 13),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [103000.5, 103000.5, 121520.5]


@pytest.mark.parametrize(
    "at",
    ["input_datetime.wake", "sensor.next_alarm", "{entity_id: sensor.next_alarm, offset: '-00:05:00'}", "'{{ today_at(\"10:00\") }}'"],
)
def test_time_triggers_at_anything_but_a_time_of_day_are_refused(home_assistant, tmp_path, at):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5))

    with pytest.raises(TemplateFileError, match="time of day"):
        run_backtest(
            home_assistant,
            tmp_path,
            f"""
            - triggers:
                - trigger: time
                  at: ["10:30", {at}]
              sensor:
                - name: Distance
                  state: "{{{{ states('sensor.distance') }}}}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 10),
        )


def test_time_triggers_fire_only_on_their_weekdays(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(*[0.5] * 48))

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: time
              at: "10:00"
              weekday: sat
          sensor:
            - name: Day it last fired
              state: "{{ states('sensor.distance') | float(0) * 0 + now().day }}"
        """,
        utc(2026, 11, 27, 0),
        utc(2026, 11, 29, 0),
    )

    assert {float(row["new_mean"]) for row in read_csv(result)} == {28.0}


def test_variables_reading_the_trigger_log_nothing_and_find_the_inputs_each_trigger_reads(
    home_assistant, tmp_path, caplog
):
    home_assistant.add_statistic(measurement("sensor.used", "kWh"), hourly(1.0, 2.0, 2.0))
    home_assistant.add_statistic(measurement("sensor.unused", "kWh"), hourly(0.0, 0.0, 0.0))
    home_assistant.add_statistic(measurement("sensor.price", "EUR"), hourly(3.0, 3.0, 3.0))

    with caplog.at_level(logging.WARNING):
        result = run_backtest(
            home_assistant,
            tmp_path,
            """
            - triggers:
                - trigger: state
                  entity_id: sensor.used
                  id: used
                - trigger: time_pattern
                  minutes: 30
                  id: tick
              variables:
                used: "{{ trigger.to_state.state | float(none) if trigger.id == 'used' else none }}"
                price: "{{ states('sensor.price') | float if trigger.id == 'tick' else 0 }}"
              sensor:
                - name: Cost
                  state: "{{ (used or 0) * 10 + price }}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 12),
        )

    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING] == []
    assert [float(row["new_mean"]) for row in read_csv(result)] == [10.0, 20.0, 3.0]


def test_inputs_covering_part_of_the_period_are_reported_with_a_warning(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.5, 0.5, 0.5))
    home_assistant.add_statistic(
        measurement("sensor.offset", "m"), hourly(0.1, 0.1, first_hour="2026-11-27T11:00:00+00:00")
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Corrected distance
              state: "{{ states('sensor.distance') | float + states('sensor.offset') | float }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 13),
    )

    assert result.summary["input_coverage"] == {
        "sensor.distance": {
            "first_hour": "2026-11-27T09:00:00+00:00",
            "last_hour": "2026-11-27T12:00:00+00:00",
            "missing_hours": 0,
        },
        "sensor.offset": {
            "first_hour": "2026-11-27T11:00:00+00:00",
            "last_hour": "2026-11-27T12:00:00+00:00",
            "missing_hours": 2,
        },
    }
    assert result.summary["warnings"] == [
        "sensor.offset has no statistics for 2 of the period's 4 hours, which aren't replayed"
    ]
    assert len(read_csv(result)) == 2
    report = result.html_report()
    assert "sensor.offset has no statistics for 2 of the period&#x27;s 4 hours" in report
    assert re.search(r"sensor.offset</td>\s*<td>2026-11-27T11:00:00\+00:00</td>\s*<td>2026-11-27T12:00:00\+00:00</td>\s*<td>2</td>", report)


def test_inputs_whose_statistics_never_overlap_the_period_together_are_refused(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.5))
    home_assistant.add_statistic(
        measurement("sensor.offset", "m"), hourly(0.1, 0.1, first_hour="2026-11-27T11:00:00+00:00")
    )

    with pytest.raises(NoHoursToReplayError, match=r"sensor.distance .*09:00.*10:00.*sensor.offset .*11:00.*12:00"):
        run_backtest(
            home_assistant,
            tmp_path,
            """
            - sensor:
                - name: Corrected distance
                  state: "{{ states('sensor.distance') | float + states('sensor.offset') | float }}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 13),
        )


def test_inputs_with_no_statistics_in_the_period_are_refused(home_assistant, tmp_path):
    home_assistant.add_statistic(
        measurement("sensor.distance", "m"), hourly(0.5, first_hour="2026-12-08T17:00:00+00:00")
    )

    with pytest.raises(NoHoursToReplayError, match="sensor.distance has none"):
        run_backtest(
            home_assistant,
            tmp_path,
            """
            - sensor:
                - name: Scaled distance
                  state: "{{ states('sensor.distance') | float * 6 }}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 13),
        )


def test_templates_with_no_inputs_with_statistics_replay_every_hour_of_the_period(home_assistant, tmp_path):
    home_assistant.set_state("input_number.scale", "2")

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Scaled hour
              state: "{{ now().hour * states('input_number.scale') | float }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [18.0, 20.0, 22.0]
    assert result.summary["input_coverage"] == {}
    assert result.summary["warnings"] == []


def test_total_increasing_sums_count_an_input_rising_then_resetting_within_an_hour(home_assistant, tmp_path):
    daily_fee = hourly_totals((7.0, 100.0), (7.02, 100.02), (0.0, 100.04), (0.02, 100.06))
    home_assistant.add_statistic(total("sensor.daily_fee", "EUR"), daily_fee)
    home_assistant.add_statistic(total("sensor.daily_fee_copy", "EUR"), daily_fee)

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Daily fee copy
              state_class: total_increasing
              state: "{{ states('sensor.daily_fee') | float }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 13),
    )

    rows = read_csv(result)
    assert [float(row["new_sum"]) for row in rows] == pytest.approx([100.0, 100.02, 100.04, 100.06])
    assert [row["new_reset"] for row in rows] == ["False", "False", "True", "False"]
    assert result.summary["new_reset_hours"] == ["2026-11-27T11:00:00+00:00"]
    assert "Hours the new sum counted a reset: 2026-11-27T11:00:00+00:00" in result.html_report()


def test_hours_with_no_trigger_keep_the_value_but_not_the_reset_of_the_hour_before(home_assistant, tmp_path):
    meter = hourly_totals((10.0, 0.0), (20.0, 10.0), (1.0, 12.0), (1.0, 12.0))
    home_assistant.add_statistic(total("sensor.meter", "kWh"), meter)
    home_assistant.add_statistic(total("sensor.meter_copy", "kWh"), meter)

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: state
              entity_id: sensor.meter
          sensor:
            - name: Meter copy
              state_class: total_increasing
              state: "{{ states('sensor.meter') | float }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 13),
    )

    rows = read_csv(result)
    assert [(float(row["new_state"]), float(row["new_sum"])) for row in rows] == [
        (10.0, 0.0), (20.0, 10.0), (1.0, 12.0), (1.0, 12.0)
    ]
    assert [row["new_reset"] for row in rows] == ["False", "False", "True", "False"]


def settings_file(tmp_path, yaml_text):
    return textwrap.dedent(yaml_text)


RUNNING_TOTAL = """
- sensor:
    - name: Running total
      state: "{{ this.state | float(0) + states('input_number.step') | float }}"
"""


def test_dated_settings_change_an_input_at_their_boundary_within_one_replay(home_assistant, tmp_path):
    settings = load_settings(
        settings_file(
            tmp_path,
            """
            - until: 2026-11-27T11:00
              input_number.step: 1
            - from: 2026-11-27T11:00
              input_number.step: 10
            """,
        )
    )

    result = run_backtest(
        home_assistant, tmp_path, RUNNING_TOTAL, utc(2026, 11, 27, 9), utc(2026, 11, 27, 13), settings=settings
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [1.0, 2.0, 12.0, 22.0]
    assert result.summary["setting_changes"] == [
        {"hour": "2026-11-27T11:00:00+00:00", "entity_id": "input_number.step", "state": "10"}
    ]
    assert "Settings changed: input_number.step to 10 at 2026-11-27T11:00:00+00:00" in result.html_report()


def test_later_settings_sections_override_earlier_ones_for_the_hours_they_cover(home_assistant, tmp_path):
    settings = load_settings(
        settings_file(
            tmp_path,
            """
            - input_number.step: 1
            - from: 2026-11-27T10:00+00:00
              until: 2026-11-27T11:00+00:00
              input_number.step: 5
            """,
        )
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        RUNNING_TOTAL,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
        settings=settings + [SettingsSection({"input_number.unused": "on"})],
    )

    assert [float(row["new_mean"]) for row in read_csv(result)] == [1.0, 6.0, 7.0]
    assert [change["hour"] for change in result.summary["setting_changes"]] == [
        "2026-11-27T10:00:00+00:00",
        "2026-11-27T11:00:00+00:00",
    ]


def test_an_entity_set_for_only_part_of_the_period_is_refused(home_assistant, tmp_path):
    home_assistant.set_state("input_number.step", "3")
    settings = load_settings(
        settings_file(
            tmp_path,
            """
            - until: 2026-11-27T11:00
              input_number.step: 1
            """,
        )
    )

    with pytest.raises(SettingsError, match=r"input_number.step is not set from 2026-11-27T11:00:00\+00:00"):
        run_backtest(
            home_assistant, tmp_path, RUNNING_TOTAL, utc(2026, 11, 27, 9), utc(2026, 11, 27, 13), settings=settings
        )


@pytest.mark.parametrize(
    "yaml_text, problem",
    [
        ("- from: yesterday\n  input_number.step: 1\n", "from"),
        ("- 3\n", "section"),
        ("just text\n", "mapping"),
        ("- form: 2026-06-01T12:00\n  input_number.step: 1\n", "form"),
        ("- from: 2026-06-01T12:00\n  until: 2026-06-01T12:00\n  input_number.step: 1\n", "before"),
        ("- from: 2026-11-23T14:18\n  input_number.step: 1\n", "on the hour"),
        ("- from: 2026-11-23T10:00+05:30\n  input_number.step: 1\n", r"in UTC.* use .*T09:30:00\+05:30 or .*T10:30"),
    ],
)
def test_settings_files_that_cannot_be_read_are_refused(tmp_path, yaml_text, problem):
    with pytest.raises(SettingsError, match=problem):
        load_settings(settings_file(tmp_path, yaml_text))


@pytest.mark.parametrize(
    "variable, reads",
    [
        ("{{ states('sensor.distance') | float }}", "sensor.distance"),
        ("{{ states('input_boolean.correct') == 'on' }}", "input_boolean.correct"),
        ("{{ now().hour }}", "the clock"),
    ],
    ids=["an input with statistics", "a setting that changes", "the clock"],
)
def test_a_state_based_sensor_is_refused_when_its_variables_read_what_changes(
    home_assistant, tmp_path, variable, reads
):
    """Home Assistant renders a state-based entity's variables once, at setup, and holds them."""
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5, 0.6))
    settings_with_a_change = [
        SettingsSection({"input_boolean.correct": "on"}, end=utc(2026, 11, 27, 10)),
        SettingsSection({"input_boolean.correct": "off"}, start=utc(2026, 11, 27, 10)),
    ]

    with pytest.raises(FrozenVariablesError, match=f"reading: reads {re.escape(reads)}"):
        run_backtest(
            home_assistant,
            tmp_path,
            f"""
            - variables:
                reading: "{variable}"
              sensor:
                - name: Distance read
                  state: "{{{{ states('sensor.distance') | float }}}}"
            """,
            utc(2026, 11, 27, 9),
            utc(2026, 11, 27, 11),
            settings=settings_with_a_change,
        )
