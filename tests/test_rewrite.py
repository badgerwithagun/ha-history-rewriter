import hashlib
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from fake_home_assistant import FakeHomeAssistant
from ha_history_rewriter import HomeAssistantClient, HomeAssistantError
from ha_history_rewriter.backup import backup_id, legacy_backup_name, read_backups
from ha_history_rewriter.command_line_runs import rewrite
from ha_history_rewriter.rewrite import EnergyCost, RewriteError, UndoError, UtilityMeter, undo
from ha_history_rewriter.spook_writer import SpookWriter
from test_backtest import hourly, hourly_totals, measurement, read_csv, template_yaml, total, utc

MILLIMETRES_TEMPLATE = """
- sensor:
    - name: Distance millimetres
      unit_of_measurement: mm
      state_class: measurement
      state: "{{ states('sensor.distance') | float * 1000 }}"
"""

KILOWATT_HOURS_TEMPLATE = """
- sensor:
    - name: Energy kWh
      unit_of_measurement: kWh
      state_class: total_increasing
      state: "{{ states('sensor.energy_wh') | float / 1000 }}"
"""

FROM_EIGHT = {"first_hour": "2026-11-27T08:00:00+00:00"}


def run_rewrite(home_assistant, tmp_path, yaml_text, period_start, period_end, **options):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client, \
            (tmp_path / "backups.jsonl").open("a") as backup:
        return rewrite(
            client,
            template_yaml(yaml_text),
            period_start,
            period_end,
            backup=backup,
            log_file=tmp_path / "rewrites.jsonl",
            **options,
        )


def saved_backup(tmp_path, key):
    """The backup a run wrote to backups.jsonl, by its backup_id."""
    [backup] = [backup for backup in read_backups((tmp_path / "backups.jsonl").read_text()) if backup_id(backup) == key]
    return backup


def run_undo(home_assistant, tmp_path, key, recorder=None):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        return undo(SpookWriter(client, recorder), saved_backup(tmp_path, key), tmp_path / "rewrites.jsonl")


def stored_means(home_assistant, statistic_id):
    return {
        hour: row["mean"]
        for hour, row in hours_and_rows(home_assistant, statistic_id)
    }


def stored_totals(home_assistant, statistic_id):
    return {
        hour: (pytest.approx(row["state"]), pytest.approx(row["sum"]))
        for hour, row in hours_and_rows(home_assistant, statistic_id)
    }


def hours_and_rows(home_assistant, statistic_id):
    return [
        (utc_hour(start), row) for start, row in sorted(home_assistant.statistics[statistic_id].items())
    ]


def utc_hour(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).hour


def log_entries(tmp_path):
    return [json.loads(line) for line in (tmp_path / "rewrites.jsonl").read_text().splitlines()]


def energy_from_nine(home_assistant, *watt_hours):
    home_assistant.add_statistic(
        total("sensor.energy_wh", "Wh"), hourly_totals(*((value, value - 1000.0) for value in watt_hours))
    )


def kilowatt_hours_from_eight(home_assistant):
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"),
        hourly_totals((0.5, 9.5), (1.0, 10.0), (1.5, 10.4), (2.1, 11.1), (2.6, 11.6), **FROM_EIGHT),
    )


ORIGINAL_KILOWATT_HOURS = {8: (0.5, 9.5), 9: (1.0, 10.0), 10: (1.5, 10.4), 11: (2.1, 11.1), 12: (2.6, 11.6)}


def test_rewrite_writes_the_replayed_hours_after_backing_up_the_old_ones(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, 513.0, 519.0))

    result = run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 512.0, 10: 514.0, 11: 520.0}
    backup = saved_backup(tmp_path, result.backup_id)
    assert [row["mean"] for row in backup["rows"]] == [511.0, 513.0, 519.0]
    [entry] = log_entries(tmp_path)
    assert entry | {"time": None} == {
        "time": None,
        "action": "rewrite",
        "statistic_id": "sensor.distance_millimetres",
        "period_start": "2026-11-27T09:00:00+00:00",
        "period_end": "2026-11-27T12:00:00+00:00",
        "row_count": 3,
        "backup": result.backup_id,
        "template_sha256": hashlib.sha256(MILLIMETRES_TEMPLATE.encode()).hexdigest(),
        "new_hours": [],
        "cleared_hours": [],
    }


def test_rewrite_is_a_dry_run_unless_told_to_write(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, None, 519.0))

    result = run_rewrite(home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12))

    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 511.0, 11: 519.0}
    assert result.backup_id is None
    assert not (tmp_path / "rewrites.jsonl").exists()
    assert result.overwritten_hours == [utc(2026, 11, 27, 9), utc(2026, 11, 27, 11)]
    assert result.new_hours == [utc(2026, 11, 27, 10)]


def test_a_circular_mean_is_refused_before_anything_is_backed_up(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm") | {"mean_type": 2}, hourly(511.0))
    period = utc(2026, 11, 27, 9), utc(2026, 11, 27, 10)

    [refusal] = run_rewrite(home_assistant, tmp_path, MILLIMETRES_TEMPLATE, *period).refusals
    assert "circular mean" in refusal
    with pytest.raises(RewriteError, match="circular mean"):
        run_rewrite(home_assistant, tmp_path, MILLIMETRES_TEMPLATE, *period, write=True)

    assert (tmp_path / "backups.jsonl").read_text() == ""


def test_rewrite_writes_hours_the_statistic_had_no_row_for_and_logs_them(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, None, 519.0))

    run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 512.0, 10: 514.0, 11: 520.0}
    assert log_entries(tmp_path)[0]["new_hours"] == ["2026-11-27T10:00:00+00:00"]


def test_hours_the_replay_leaves_blank_are_cleared_so_the_period_holds_only_the_replay(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, None, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, 513.0, 519.0))

    dry_run = run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12)
    )
    run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    assert dry_run.cleared_hours == [utc(2026, 11, 27, 10)]
    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 512.0, 11: 520.0}
    assert log_entries(tmp_path)[0]["cleared_hours"] == ["2026-11-27T10:00:00+00:00"]


def test_hours_that_start_at_half_past_in_the_time_zone_are_rewritten(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(1.0, 2.0, 3.0))
    india = ZoneInfo("Asia/Kolkata")

    run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE,
        datetime(2026, 11, 27, 15, 30, tzinfo=india), datetime(2026, 11, 27, 16, 30, tzinfo=india), write=True,
    )
    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 1.0, 10: 514.0, 11: 3.0}

    with pytest.raises(RewriteError, match=r"start must be on the hour in UTC.* use .*T14:30:00\+05:30 or .*T15:30"):
        run_rewrite(
            home_assistant, tmp_path, MILLIMETRES_TEMPLATE,
            datetime(2026, 11, 27, 15, tzinfo=india), datetime(2026, 11, 27, 16, 30, tzinfo=india),
        )


def test_a_period_can_start_in_the_hour_the_clock_goes_back(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), [
        {"start": f"2026-10-25T{hour:02}:00:00+00:00", "mean": 0.5, "min": 0.5, "max": 0.5} for hour in range(3)
    ])
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), [
        {"start": f"2026-10-25T{hour:02}:00:00+00:00", "mean": 1.0, "min": 1.0, "max": 1.0} for hour in range(3)
    ])
    london = ZoneInfo("Europe/London")
    run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE,
        datetime(2026, 10, 25, 1, tzinfo=london, fold=1), datetime(2026, 10, 25, 2, tzinfo=london), write=True,
    )
    assert stored_means(home_assistant, "sensor.distance_millimetres") == {0: 1.0, 1: 500.0, 2: 1.0}


def test_a_period_ending_less_than_15_minutes_ago_is_cut_short_at_the_hour_before(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, 513.0, 519.0))

    result = run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
        write=True, now=utc(2026, 11, 27, 12, 14),
    )

    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 512.0, 10: 514.0, 11: 519.0}
    assert result.period_end == utc(2026, 11, 27, 11)
    assert log_entries(tmp_path)[0]["period_end"] == "2026-11-27T11:00:00+00:00"


def test_rewrite_imports_in_batches(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, 513.0, 519.0))

    run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
        write=True, batch_size=2,
    )

    assert [len(service_data["stats"]) for service_data in home_assistant.imports] == [2, 1]


def test_a_new_sum_carries_on_from_the_row_before_the_period_and_later_sums_carry_on_from_it(
    home_assistant, tmp_path
):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    kilowatt_hours_from_eight(home_assistant)

    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    assert stored_totals(home_assistant, "sensor.energy_kwh") == {
        8: (0.5, 9.5), 9: (1.0, 10.0), 10: (1.5, 10.5), 11: (2.0, 11.0), 12: (2.6, 11.5)
    }
    assert home_assistant.sum_adjustments == [
        {"statistic_id": "sensor.energy_kwh", "start_time": "2026-11-27T12:00:00+00:00", "adjustment": pytest.approx(-0.1)}
    ]
    assert log_entries(tmp_path)[0]["sum_adjustment"] == {
        "start_time": "2026-11-27T12:00:00+00:00", "adjustment": pytest.approx(-0.1)
    }
    assert result.sum_adjustment == pytest.approx(-0.1)


def test_the_dry_run_report_shows_the_sums_the_rewrite_writes(home_assistant, tmp_path):
    home_assistant.add_statistic(
        total("sensor.energy_wh", "Wh"),
        hourly_totals((1000.0, 0.0), (1500.0, 500.0), (2000.0, 1000.0), (2500.0, 1500.0), **FROM_EIGHT),
    )
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"),
        hourly_totals(
            (0.0, 9.0), (1.0, 10.0), (1.8, 10.8), (2.6, 11.6), (3.4, 12.4), first_hour="2026-11-27T07:00:00+00:00"
        ),
    )

    dry_run = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12)
    )
    reported_sums = {
        datetime.fromisoformat(row["start"]).hour: float(row["new_sum"])
        for row in read_csv(dry_run.backtest)
        if row["new_sum"]
    }
    run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    written_sums = {
        hour: row["sum"] for hour, row in hours_and_rows(home_assistant, "sensor.energy_kwh") if hour in reported_sums
    }
    assert reported_sums == pytest.approx({9: 10.5, 10: 11.0, 11: 11.5})
    assert written_sums == pytest.approx(reported_sums)


def blank_ten_o_clock(home_assistant):
    home_assistant.add_statistic(
        total("sensor.energy_wh", "Wh"),
        [
            {"start": "2026-11-27T09:00:00+00:00", "state": 1000.0, "sum": 0.0},
            {"start": "2026-11-27T11:00:00+00:00", "state": 2000.0, "sum": 1000.0},
            {"start": "2026-11-27T12:00:00+00:00", "state": 2500.0, "sum": 1500.0},
        ],
    )
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"),
        hourly_totals((0.5, 9.5), (1.0, 10.0), (1.8, 10.8), (2.6, 11.6), (3.4, 12.4), (4.2, 13.2), **FROM_EIGHT),
    )


def test_a_blank_hour_inside_a_sum_rewrite_is_cleared_and_its_change_counted_in_the_next_hour(
    home_assistant, tmp_path
):
    blank_ten_o_clock(home_assistant)

    run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 13), write=True
    )

    assert stored_totals(home_assistant, "sensor.energy_kwh") == {
        8: (0.5, 9.5), 9: (1.0, 10.0), 11: (2.0, 11.0), 12: (2.5, 11.5), 13: (4.2, 12.3)
    }


def test_blank_hours_at_the_end_of_a_sum_rewrite_are_cleared_and_later_sums_join_the_last_hour_written(
    home_assistant, tmp_path
):
    energy_from_nine(home_assistant, 1000.0, 1500.0)
    kilowatt_hours_from_eight(home_assistant)

    run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    assert stored_totals(home_assistant, "sensor.energy_kwh") == {
        8: (0.5, 9.5), 9: (1.0, 10.0), 10: (1.5, 10.5), 12: (2.6, 11.7)
    }


def test_a_backfill_before_a_sum_began_starts_from_zero_and_its_first_rows_carry_on_from_it(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"), [{"start": "2026-11-27T12:00:00+00:00", "state": 2.6, "sum": 0.2}]
    )

    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    assert stored_totals(home_assistant, "sensor.energy_kwh") == {
        9: (1.0, 0.0), 10: (1.5, 0.5), 11: (2.0, 1.0), 12: (2.6, 1.2)
    }
    assert len(result.new_hours) == 3


def test_undoing_a_backfill_into_an_empty_statistic_leaves_it_empty(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520, 0.530))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), [])
    result = run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 13), write=True
    )

    run_undo(home_assistant, tmp_path, result.backup_id)

    assert home_assistant.statistics["sensor.distance_millimetres"] == {}
    assert log_entries(tmp_path)[1] | {"time": None} == {
        "time": None,
        "action": "undo",
        "statistic_id": "sensor.distance_millimetres",
        "backup": result.backup_id,
        "period_start": "2026-11-27T09:00:00+00:00",
        "period_end": "2026-11-27T13:00:00+00:00",
        "restored_row_count": 0,
    }


def test_undoing_a_sum_rewrite_returns_every_row_to_how_it_was(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    kilowatt_hours_from_eight(home_assistant)
    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )

    run_undo(home_assistant, tmp_path, result.backup_id)

    assert stored_totals(home_assistant, "sensor.energy_kwh") == ORIGINAL_KILOWATT_HOURS
    assert [(entry["action"], entry.get("adjustment")) for entry in log_entries(tmp_path)] == [
        ("rewrite", None),
        ("sum_adjusting", pytest.approx(-0.1)),
        ("sum_adjusted", pytest.approx(-0.1)),
        ("undo", None),
        ("sum_adjusting", pytest.approx(0.1)),
        ("sum_adjusted", pytest.approx(0.1)),
    ]


def test_undo_puts_back_the_hours_a_rewrite_cleared(home_assistant, tmp_path):
    blank_ten_o_clock(home_assistant)
    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 13), write=True
    )

    run_undo(home_assistant, tmp_path, result.backup_id)

    assert stored_totals(home_assistant, "sensor.energy_kwh") == {
        8: (0.5, 9.5), 9: (1.0, 10.0), 10: (1.8, 10.8), 11: (2.6, 11.6), 12: (3.4, 12.4), 13: (4.2, 13.2)
    }


def test_undo_can_be_repeated_to_finish_one_that_failed_part_way(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    kilowatt_hours_from_eight(home_assistant)
    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )
    home_assistant.fail_service_calls("home_assistant_error", "Recorder busy")
    with pytest.raises(HomeAssistantError):
        run_undo(home_assistant, tmp_path, result.backup_id)
    home_assistant.service_failure = None

    run_undo(home_assistant, tmp_path, result.backup_id)

    assert stored_totals(home_assistant, "sensor.energy_kwh") == ORIGINAL_KILOWATT_HOURS


def test_undo_refuses_while_a_later_rewrite_of_the_statistic_stands(home_assistant, tmp_path):
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, 513.0, 519.0))
    first = run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )
    second = run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 10), utc(2026, 11, 27, 12), write=True
    )

    with pytest.raises(UndoError, match=re.escape(second.backup_id)):
        run_undo(home_assistant, tmp_path, first.backup_id)
    run_undo(home_assistant, tmp_path, second.backup_id)
    run_undo(home_assistant, tmp_path, first.backup_id)

    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 511.0, 10: 513.0, 11: 519.0}


def test_rewrite_and_undo_refuse_where_home_assistant_could_only_clear_the_whole_statistic(tmp_path):
    with FakeHomeAssistant(ha_version="2026.11.3") as home_assistant:
        energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
        kilowatt_hours_from_eight(home_assistant)
        home_assistant.add_statistic(total("sensor.energy_kwh_cost", "EUR"), hourly_totals((2.0, 20.0)))
        options = {"derived": [EnergyCost("sensor.energy_kwh_cost", price=0.25)]}

        dry_run = run_rewrite(
            home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), **options
        )
        with pytest.raises(RewriteError, match="2026.12"):
            run_rewrite(
                home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
                write=True, **options,
            )

        assert [refusal.split(":")[0] for refusal in dry_run.refusals + dry_run.derived[0].refusals] == [
            "sensor.energy_kwh", "sensor.energy_kwh_cost"
        ]
        assert stored_totals(home_assistant, "sensor.energy_kwh") == ORIGINAL_KILOWATT_HOURS
        assert not (tmp_path / "rewrites.jsonl").exists()


def test_rewrite_mirrors_the_new_sum_into_a_utility_meter_that_resets_each_day(home_assistant, tmp_path):
    from_nine_pm = {"first_hour": "2026-11-27T21:00:00+00:00"}
    home_assistant.add_statistic(
        total("sensor.energy_wh", "Wh"),
        hourly_totals((1000.0, 0.0), (1500.0, 500.0), (2100.0, 1100.0), (2600.0, 1600.0),
                      first_hour="2026-11-27T22:00:00+00:00"),
    )
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"),
        hourly_totals((0.5, 9.5), (1.0, 10.0), (1.5, 10.5), (2.1, 11.1), (2.6, 11.6), **from_nine_pm),
    )
    home_assistant.add_statistic(
        total("sensor.energy_kwh_daily", "kWh"),
        hourly_totals((2.5, 49.5), (3.0, 50.0), (3.5, 50.5), (0.5, 51.0), (1.0, 51.5), (1.2, 51.7), **from_nine_pm),
    )

    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 22), utc(2026, 11, 28, 2),
        write=True, derived=[UtilityMeter("sensor.energy_kwh_daily", cycle="daily")],
    )

    assert stored_totals(home_assistant, "sensor.energy_kwh_daily") == {
        21: (2.5, 49.5), 22: (3.0, 50.0), 23: (3.5, 50.5), 0: (0.6, 51.1), 1: (1.1, 51.6), 2: (1.2, 51.8)
    }
    [meter] = result.derived
    [meter_entry] = [
        entry for entry in log_entries(tmp_path)
        if entry["action"] == "rewrite" and entry["statistic_id"] == "sensor.energy_kwh_daily"
    ]
    assert (meter_entry["derived_from"], meter_entry["backup"]) == ("sensor.energy_kwh", meter.backup_id)
    assert meter.sum_adjustment == pytest.approx(0.1)


def test_rewrite_prices_each_hour_of_the_new_sum_into_an_energy_cost_sum(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2100.0)
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"), hourly_totals((0.5, 9.5), (1.0, 10.0), (1.5, 10.5), (2.1, 11.1), **FROM_EIGHT)
    )
    home_assistant.add_statistic(
        total("sensor.energy_kwh_cost", "EUR"),
        hourly_totals((1.9, 19.9), (2.0, 20.0), (2.1, 20.1), (2.3, 20.35), (2.4, 20.4), **FROM_EIGHT),
    )

    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
        write=True, derived=[EnergyCost("sensor.energy_kwh_cost", price=0.25)],
    )

    assert stored_totals(home_assistant, "sensor.energy_kwh_cost") == {
        8: (1.9, 19.9), 9: (2.025, 20.025), 10: (2.15, 20.15), 11: (2.3, 20.3), 12: (2.4, 20.35)
    }
    assert result.derived[0].sum_adjustment == pytest.approx(-0.05)


def test_rewrite_prices_each_hour_at_that_hours_mean_of_a_price_sensor(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2100.0)
    home_assistant.add_statistic(
        total("sensor.energy_kwh", "kWh"), hourly_totals((0.5, 9.5), (1.0, 10.0), (1.5, 10.5), (2.1, 11.1), **FROM_EIGHT)
    )
    home_assistant.add_statistic(
        total("sensor.energy_kwh_cost", "EUR"),
        hourly_totals((1.9, 19.9), (2.0, 20.0), (2.1, 20.1), (2.3, 20.35), (2.4, 20.4), **FROM_EIGHT),
    )
    home_assistant.add_statistic(measurement("sensor.energy_price", "EUR/kWh"), hourly(0.2, 0.3, 0.4))

    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
        write=True, derived=[EnergyCost("sensor.energy_kwh_cost", price_entity="sensor.energy_price")],
    )

    assert stored_totals(home_assistant, "sensor.energy_kwh_cost") == {
        8: (1.9, 19.9), 9: (2.0, 20.0), 10: (2.15, 20.15), 11: (2.39, 20.39), 12: (2.4, 20.44)
    }
    assert result.derived[0].sum_adjustment == pytest.approx(0.04)


def test_an_energy_cost_from_a_price_sensor_refuses_hours_of_use_the_sensor_has_no_price_for(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2100.0)
    kilowatt_hours_from_eight(home_assistant)
    home_assistant.add_statistic(total("sensor.energy_kwh_cost", "EUR"), hourly_totals((2.0, 20.0), **FROM_EIGHT))
    home_assistant.add_statistic(measurement("sensor.energy_price", "EUR/kWh"), hourly(0.2, None, 0.4))
    options = {"derived": [EnergyCost("sensor.energy_kwh_cost", price_entity="sensor.energy_price")]}

    dry_run = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), **options
    )
    with pytest.raises(RewriteError, match=r"sensor\.energy_price has no price for 1 hour of use: 2026-11-27T10:00"):
        run_rewrite(
            home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
            write=True, **options,
        )

    [refusal] = dry_run.derived[0].refusals
    assert refusal.startswith("sensor.energy_price has no price for 1 hour of use: 2026-11-27T10:00")
    assert dry_run.derived[0].new_hours
    assert not (tmp_path / "rewrites.jsonl").exists()


def test_an_energy_cost_refuses_a_price_sensor_priced_per_another_unit(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2100.0)
    kilowatt_hours_from_eight(home_assistant)
    home_assistant.add_statistic(total("sensor.energy_kwh_cost", "EUR"), hourly_totals((2.0, 20.0), **FROM_EIGHT))
    home_assistant.add_statistic(measurement("sensor.energy_price", "EUR/Wh"), hourly(0.0002, 0.0003, 0.0004))

    with pytest.raises(RewriteError, match=r"priced in EUR/Wh, but sensor\.energy_kwh is in kWh"):
        run_rewrite(
            home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
            write=True, derived=[EnergyCost("sensor.energy_kwh_cost", price_entity="sensor.energy_price")],
        )


def test_an_energy_cost_points_a_price_entity_without_statistics_at_a_template_sensor(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2100.0)
    kilowatt_hours_from_eight(home_assistant)
    home_assistant.add_statistic(total("sensor.energy_kwh_cost", "EUR"), hourly_totals((2.0, 20.0), **FROM_EIGHT))
    options = {"derived": [EnergyCost("sensor.energy_kwh_cost", price_entity="input_number.energy_price")]}

    dry_run = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), **options
    )
    with pytest.raises(RewriteError, match=r"input_number\.energy_price has no statistics.*template sensor"):
        run_rewrite(
            home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
            write=True, **options,
        )

    [refusal] = dry_run.derived[0].refusals
    assert refusal.startswith("input_number.energy_price has no statistics")
    assert dry_run.derived[0].new_hours


def test_a_dry_run_reports_how_far_the_later_sums_would_shift(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    kilowatt_hours_from_eight(home_assistant)

    result = run_rewrite(home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12))

    assert result.sum_adjustment == pytest.approx(-0.1)
    assert stored_totals(home_assistant, "sensor.energy_kwh") == ORIGINAL_KILOWATT_HOURS


def test_undo_refuses_when_the_log_cannot_say_whether_a_sum_shift_was_made(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    kilowatt_hours_from_eight(home_assistant)
    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )
    log_file = tmp_path / "rewrites.jsonl"
    log_file.write_text("".join(line + "\n" for line in log_file.read_text().splitlines() if "sum_adjusted" not in line))

    with pytest.raises(UndoError, match="sum_adjusting"):
        run_undo(home_assistant, tmp_path, result.backup_id)


def test_a_sum_shift_home_assistant_rejects_is_logged_as_not_made(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    kilowatt_hours_from_eight(home_assistant)
    home_assistant.fail_command("recorder/adjust_sum_statistics", "home_assistant_error", "Recorder busy")
    with pytest.raises(HomeAssistantError):
        run_rewrite(
            home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12),
            write=True,
        )
    run_undo(home_assistant, tmp_path, log_entries(tmp_path)[0]["backup"])

    assert [entry["action"] for entry in log_entries(tmp_path)] == [
        "rewrite", "sum_adjusting", "sum_adjust_failed", "undo"
    ]
    assert stored_totals(home_assistant, "sensor.energy_kwh") == ORIGINAL_KILOWATT_HOURS


def test_undo_finds_a_run_logged_by_the_path_of_its_backup_file_as_versions_before_backup_ids_did(
    home_assistant, tmp_path
):
    energy_from_nine(home_assistant, 1000.0, 1500.0, 2000.0)
    kilowatt_hours_from_eight(home_assistant)
    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12), write=True
    )
    path = f"/config/backups/{legacy_backup_name(saved_backup(tmp_path, result.backup_id))}"
    legacy_entries = [
        {key: value for key, value in entry.items() if key != "backup"} | {"backup_file": path}
        for entry in log_entries(tmp_path)
    ]
    (tmp_path / "rewrites.jsonl").write_text("".join(json.dumps(entry) + "\n" for entry in legacy_entries))

    run_undo(home_assistant, tmp_path, result.backup_id)

    assert stored_totals(home_assistant, "sensor.energy_kwh") == ORIGINAL_KILOWATT_HOURS
    assert {entry.get("backup") or entry["backup_file"] for entry in log_entries(tmp_path)} == {path}
