import pytest

from fake_home_assistant import FakeHomeAssistant
from ha_history_rewriter.backtest import SettingsSection
from test_backtest import SCALED_DISTANCE, hourly, hourly_totals, measurement, read_csv, run_backtest, total, utc


def test_hours_with_state_history_are_compiled_from_it_as_the_recorder_does(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9, 0.9))
    home_assistant.add_history(
        "sensor.distance",
        [
            ("2026-11-27T08:50:00+00:00", "0.5"),
            ("2026-11-27T09:15:00+00:00", "0.6"),
            ("2026-11-27T09:45:00+00:00", "0.4"),
            ("2026-11-27T10:30:00+00:00", "0.7"),
        ],
    )
    home_assistant.set_state("input_number.scale", "1000")

    result = run_backtest(home_assistant, tmp_path, SCALED_DISTANCE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 11))

    assert [
        (float(row["new_mean"]), float(row["new_min"]), float(row["new_max"]), row["source"])
        for row in read_csv(result)
    ] == [(525.0, 400.0, 600.0, "states"), (550.0, 400.0, 700.0, "states")]


def test_hours_before_the_state_history_starts_replay_statistics_and_carry_this_across(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(1.0, 2.0, 9.0))
    home_assistant.add_history("sensor.distance", [("2026-11-27T10:30:00+00:00", "3"), ("2026-11-27T11:30:00+00:00", "4")])

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Running total
              state: "{{ this.state | float(0) + states('sensor.distance') | float }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 12),
    )

    assert [
        (float(row["new_mean"]), float(row["new_min"]), float(row["new_max"]), row["source"])
        for row in read_csv(result)
    ] == [(1.0, 1.0, 1.0, "statistics"), (3.0, 3.0, 3.0, "statistics"), (8.0, 6.0, 10.0, "states")]
    assert (result.summary["hours_from_statistics"], result.summary["hours_from_states"]) == (2, 1)


def test_unavailable_output_is_left_out_of_the_hour_as_the_recorder_leaves_it_out(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9))
    home_assistant.add_history(
        "sensor.distance",
        [
            ("2026-11-27T08:50:00+00:00", "0.5"),
            ("2026-11-27T09:10:00+00:00", "unavailable"),
            ("2026-11-27T09:20:00+00:00", "0.7"),
        ],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Distance millimetres
              availability: "{{ has_value('sensor.distance') }}"
              state: "{{ states('sensor.distance') | float * 1000 }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 10),
    )

    # 5-minute means: 500 carries through 09:10-09:15, 09:15-09:20 has no number, then 700 for eight periods
    [row] = read_csv(result)
    assert (float(row["new_mean"]), float(row["new_min"]), float(row["new_max"])) == (
        pytest.approx(7100 / 11),
        500.0,
        700.0,
    )


def test_sums_count_every_recorded_change_including_several_resets_in_an_hour(home_assistant, tmp_path):
    home_assistant.add_statistic(total("sensor.meter", "kWh"), hourly_totals((10.0, 0.0), (0.2, 7.2)))
    home_assistant.add_statistic(total("sensor.meter_copy", "kWh"), hourly_totals((10.0, 100.0), (0.2, 107.2)))
    home_assistant.add_history(
        "sensor.meter",
        [
            ("2026-11-27T08:50:00+00:00", "10"),
            ("2026-11-27T10:20:00+00:00", "12"),
            ("2026-11-27T10:30:00+00:00", "1"),
            ("2026-11-27T10:40:00+00:00", "5"),
            ("2026-11-27T10:50:00+00:00", "0.2"),
        ],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Meter copy
              state_class: total_increasing
              state: "{{ states('sensor.meter') | float }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 11),
    )

    assert [
        (float(row["new_state"]), pytest.approx(float(row["new_sum"])), row["new_reset"], row["source"])
        for row in read_csv(result)
    ] == [(10.0, 100.0, "False", "states"), (0.2, 107.2, "True", "states")]


def test_triggers_fire_at_each_matching_change_and_clock_time_and_the_output_holds_between(home_assistant, tmp_path):
    home_assistant.set_state("sensor.mode", "a")
    home_assistant.add_history(
        "sensor.mode",
        [
            ("2026-11-27T08:50:00+00:00", "a"),
            ("2026-11-27T09:20:00+00:00", "b"),
            ("2026-11-27T09:40:00+00:00", "c"),
            ("2026-11-27T10:15:00+00:00", "a"),
        ],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - triggers:
            - trigger: state
              entity_id: sensor.mode
              to: ["a", "c"]
            - trigger: time_pattern
              minutes: 50
          sensor:
            - name: Minute it last fired
              state: "{{ now().minute + (0 if states('sensor.mode') else 1) }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 11),
    )

    assert [
        (pytest.approx(float(row["new_mean"])), float(row["new_min"]), float(row["new_max"]), row["source"])
        for row in read_csv(result)
    ] == [(45.0, 40.0, 50.0, "states"), (355 / 12, 15.0, 50.0, "states")]


def test_templates_using_now_render_at_the_start_of_every_minute(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.5))
    home_assistant.add_history("sensor.distance", [("2026-11-27T08:50:00+00:00", "0.5")])

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Minute
              state: "{{ states('sensor.distance') | float * 0 + now().minute }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 10),
    )

    [row] = read_csv(result)
    assert (float(row["new_mean"]), float(row["new_min"]), float(row["new_max"])) == (29.5, 0.0, 59.0)


def test_recorded_states_can_be_left_out_to_replay_statistics_only(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9))
    home_assistant.add_history("sensor.distance", [("2026-11-27T08:50:00+00:00", "0.5")])
    home_assistant.set_state("input_number.scale", "1000")

    result = run_backtest(
        home_assistant,
        tmp_path,
        SCALED_DISTANCE,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 10),
        statistics_only=True,
    )

    [row] = read_csv(result)
    assert (float(row["new_mean"]), row["source"]) == (900.0, "statistics")


def test_recorded_attributes_are_set_with_each_state(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9))
    home_assistant.add_history(
        "sensor.distance",
        [
            ("2026-11-27T08:50:00+00:00", "0.5", {"pings": 9}),
            ("2026-11-27T09:30:00+00:00", "0.5", {"pings": 3}),
        ],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Pings
              state: "{{ state_attr('sensor.distance', 'pings') }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 10),
    )

    [row] = read_csv(result)
    assert (float(row["new_mean"]), float(row["new_min"]), float(row["new_max"])) == (6.0, 3.0, 9.0)


def test_a_setting_changing_within_recorded_states_re_renders_at_its_boundary(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9, 0.9))
    home_assistant.add_history("sensor.distance", [("2026-11-27T08:50:00+00:00", "0.5")])

    result = run_backtest(
        home_assistant,
        tmp_path,
        SCALED_DISTANCE,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 11),
        settings=[
            SettingsSection({"input_number.scale": "1000"}, end=utc(2026, 11, 27, 10)),
            SettingsSection({"input_number.scale": "10"}, start=utc(2026, 11, 27, 10)),
        ],
    )

    assert [(float(row["new_mean"]), row["source"]) for row in read_csv(result)] == [
        (500.0, "states"),
        (5.0, "states"),
    ]


def test_a_render_error_leaves_the_output_unavailable_at_that_moment_and_is_reported(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.source", "kWh"), hourly(0.9))
    home_assistant.add_history(
        "sensor.source",
        [
            ("2026-11-27T08:50:00+00:00", "10"),
            ("2026-11-27T09:20:00+00:00", "unavailable"),
            ("2026-11-27T09:25:00+00:00", "20"),
        ],
    )

    result = run_backtest(
        home_assistant,
        tmp_path,
        """
        - sensor:
            - name: Source copy
              state: "{{ states('sensor.source') | float }}"
        """,
        utc(2026, 11, 27, 9),
        utc(2026, 11, 27, 10),
    )

    [row] = read_csv(result)
    assert (pytest.approx(float(row["new_mean"])), float(row["new_min"]), float(row["new_max"])) == (190 / 12, 10.0, 20.0)
    assert result.summary["render_errors"] == 1
    assert result.summary["warnings"] == [
        "1 render failed and left the output unavailable, the first at 2026-11-27T09:20:00+00:00: "
        "ValueError: Template error: float got invalid input 'unavailable' when rendering template "
        "'{{ states('sensor.source') | float }}' but no default was specified"
    ]


def test_an_input_without_statistics_holds_its_first_recorded_state_before_it_and_does_not_limit_the_hours(
    home_assistant, tmp_path
):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9, 0.9))
    home_assistant.add_history("sensor.distance", [("2026-11-27T08:50:00+00:00", "0.5")])
    home_assistant.set_state("input_number.scale", "10")
    home_assistant.add_history(
        "input_number.scale", [("2026-11-27T10:30:00+00:00", "100"), ("2026-11-27T10:45:00+00:00", "10")]
    )

    result = run_backtest(home_assistant, tmp_path, SCALED_DISTANCE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 11))

    assert [
        (float(row["new_mean"]), float(row["new_min"]), float(row["new_max"]), row["source"])
        for row in read_csv(result)
    ] == [(50.0, 50.0, 50.0, "states"), (38.75, 5.0, 50.0, "states")]
    assert result.summary["warnings"] == [
        "input_number.scale has recorded states only from 2026-11-27T10:30:00+00:00, "
        "and holds its first, 100, before then"
    ]


SCALED_AND_OFFSET_DISTANCE = """
- sensor:
    - name: Scaled and offset distance
      unit_of_measurement: m
      state_class: measurement
      state: >
        {{ states('sensor.distance') | float * states('input_number.scale') | float
           + states('input_number.offset') | float }}
"""


@pytest.mark.parametrize(
    ("offset_recorded_from", "warned_start"),
    [
        ("2026-11-27T10:30:05+00:00", "2026-11-27T10:30:00+00:00"),
        ("2026-11-27T10:30:06+00:00", "between 2026-11-27T10:30:00+00:00 and 2026-11-27T10:30:06+00:00"),
    ],
)
def test_several_held_inputs_share_one_warning(home_assistant, tmp_path, offset_recorded_from, warned_start):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9, 0.9))
    home_assistant.add_history("sensor.distance", [("2026-11-27T08:50:00+00:00", "0.5")])
    home_assistant.set_state("input_number.scale", "10")
    home_assistant.add_history("input_number.scale", [("2026-11-27T10:30:00+00:00", "10")])
    home_assistant.set_state("input_number.offset", "2")
    home_assistant.add_history("input_number.offset", [(offset_recorded_from, "2")])

    result = run_backtest(
        home_assistant, tmp_path, SCALED_AND_OFFSET_DISTANCE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 11)
    )

    assert result.summary["warnings"] == [
        f"2 inputs without statistics have recorded states only from {warned_start}, "
        "and hold their first state before then: input_number.offset 2, input_number.scale 10"
    ]
    assert result.summary["held_inputs"] == {
        "input_number.offset": {"state": "2", "recorded_from": offset_recorded_from},
        "input_number.scale": {"state": "10", "recorded_from": "2026-11-27T10:30:00+00:00"},
    }
    assert "Held inputs" not in result.html_report()


def test_a_trigger_in_the_last_half_hour_fires_where_hours_start_at_half_past(tmp_path):
    with FakeHomeAssistant(time_zone="Asia/Kolkata") as home_assistant:
        home_assistant.set_state("sensor.mode", "a")
        home_assistant.add_history("sensor.mode", [("2026-11-27T08:50:00+00:00", "a")])
        result = run_backtest(
            home_assistant, tmp_path,
            """
            - triggers:
                - trigger: time
                  at: ["14:45", "15:15"]
              sensor:
                - name: Minute it last fired
                  state: "{{ now().minute + (0 if states('sensor.mode') else 1) }}"
            """,
            utc(2026, 11, 27, 9), utc(2026, 11, 27, 10),
        )
    # From 14:30 to 15:30 in India, so 45 for half an hour, then 15
    [row] = read_csv(result)
    assert (float(row["new_max"]), float(row["new_min"])) == (45.0, 15.0)
