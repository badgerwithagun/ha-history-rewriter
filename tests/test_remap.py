import json
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from ha_history_rewriter import HomeAssistantClient
from ha_history_rewriter.command_line_runs import remap
from ha_history_rewriter.recorder import restore_first_format
from ha_history_rewriter.recorder_database import RecorderDatabase
from ha_history_rewriter.remap import RemapError, Table
from ha_history_rewriter.rewrite import RewriteError, UndoError
from ha_history_rewriter.spook_writer import seconds_until_write_window
from recorder_tables import make_recorder
from recorder_tables import recorded as recorded_whole
from test_rewrite import run_undo, saved_backup

LEVEL = {"statistic_id": "sensor.level", "source": "recorder", "name": None, "unit_of_measurement": "kWh",
         "mean_type": 1, "has_sum": False}
USED = {"statistic_id": "sensor.used", "source": "recorder", "name": None, "unit_of_measurement": "kWh",
        "mean_type": 0, "has_sum": True}
DOUBLE = "old,new\n# twice as much at every level\n0,0\n100,200\n"


def utc(*arguments):
    return datetime(*arguments, tzinfo=timezone.utc)


def at(hour, minute=0, second=0):
    return utc(2026, 11, 27, hour, minute, second)


@pytest.fixture
def level(home_assistant, tmp_path):
    home_assistant.add_statistic(LEVEL, [
        {"start": "2026-11-27T09:00:00+00:00", "mean": 90.0, "min": 80.0, "max": 100.0},
        {"start": "2026-11-27T10:00:00+00:00", "mean": 70.0, "min": 60.0, "max": 80.0},
        {"start": "2026-11-27T11:00:00+00:00", "mean": 50.0, "min": 50.0, "max": 50.0},
    ])
    home_assistant.add_statistic(USED, [
        {"start": "2026-11-27T08:00:00+00:00", "state": 0.0, "sum": 0.0},
        {"start": "2026-11-27T09:00:00+00:00", "state": 20.0, "sum": 20.0},
        {"start": "2026-11-27T10:00:00+00:00", "state": 40.0, "sum": 40.0},
        {"start": "2026-11-27T11:00:00+00:00", "state": 50.0, "sum": 50.0},
    ])
    return home_assistant


def run_remap(home_assistant, tmp_path, period_end=at(12), now=at(13), **options):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client, \
            (tmp_path / "backups.jsonl").open("a") as backup:
        return remap(
            client, DOUBLE, "sensor.level", at(9), period_end, sums=["sensor.used"],
            backup=backup, log_file=tmp_path / "rewrites.jsonl", clock=lambda: now, **options,
        )


def column(home_assistant, statistic_id, field):
    return [row[field] for _, row in sorted(home_assistant.statistics[statistic_id].items())]


def test_table_interpolates_holds_its_ends_and_gives_slopes():
    table = Table.parse("old,new\n0,0\n10,10\n20,40\n")
    assert [table(value) for value in (-5, 5, 15, 20, 25)] == [0, 5, 25, 40, 40]
    assert [table.outside(value) for value in (-5, 0, 20, 25)] == [True, False, False, True]
    assert table.scale(5, 15) == 2.0
    assert (table.scale(15, 15), table.scale(5, 5), table.scale(25, 25)) == (3.0, 1.0, 0.0)


def test_table_slope_between_values_a_rounding_error_apart_is_the_slope_there():
    table = Table.parse("old,new\n0,0\n10,10\n20,40\n")
    assert table.scale(15.0, 15.000000000000002) == 3.0
    assert Table.parse("old,new\n0,0\n5000,5000\n").scale(1001.1428571428571, 1001.1428571428575) == 1.0


@pytest.mark.parametrize("text", ["old,new\n0,0\n", "old,new\n0,0\n10,5\n10,6\n", "old,new\n0,0\n10,5\n20\n"])
def test_table_refuses_too_few_points_old_values_that_dont_increase_and_bad_lines(text):
    with pytest.raises(RemapError):
        Table.parse(text)


def test_dry_run_reports_and_writes_nothing(level, tmp_path):
    result = run_remap(level, tmp_path)
    assert [(w.statistic_id, w.hours, w.sum_change, w.backup_id) for w in result.writes] == [
        ("sensor.level", 3, None, None), ("sensor.used", 3, 50.0, None),
    ]
    assert column(level, "sensor.level", "mean") == [90.0, 70.0, 50.0]
    assert not level.imports and not (tmp_path / "rewrites.jsonl").exists()


def test_maps_the_measurement_scales_the_sum_by_the_slope_and_shifts_later_sums(level, tmp_path):
    level.add_statistic(USED, [{"start": "2026-11-27T12:00:00+00:00", "state": 55.0, "sum": 55.0}])
    result = run_remap(level, tmp_path, write=True)
    assert column(level, "sensor.level", "mean") == [180.0, 140.0, 100.0]
    assert column(level, "sensor.level", "max") == [200.0, 160.0, 100.0]
    # Each hour's rises of 20, 20 and 10 count twice; 12:00 is after the period, so it's shifted by the 50 added
    assert column(level, "sensor.used", "sum") == [0.0, 40.0, 80.0, 100.0, 105.0]
    assert column(level, "sensor.used", "state") == [0.0, 20.0, 40.0, 50.0, 55.0]
    assert not level.cleared_ranges
    entries = [json.loads(line) for line in (tmp_path / "rewrites.jsonl").read_text().splitlines()]
    assert [entry["action"] for entry in entries] == ["remap", "remap", "sum_adjusting", "sum_adjusted"]
    assert [saved_backup(tmp_path, write.backup_id)["statistic_id"] for write in result.writes] == [
        "sensor.level", "sensor.used"
    ]


def test_undo_puts_back_the_hours_and_the_later_sums(level, tmp_path):
    level.add_statistic(USED, [{"start": "2026-11-27T12:00:00+00:00", "state": 55.0, "sum": 55.0}])
    result = run_remap(level, tmp_path, write=True)
    for write in result.writes:
        run_undo(level, tmp_path, write.backup_id)
    assert column(level, "sensor.level", "mean") == [90.0, 70.0, 50.0]
    assert column(level, "sensor.used", "sum") == [0.0, 20.0, 40.0, 50.0, 55.0]
    assert not level.cleared_ranges


@pytest.mark.parametrize("period_end, now, recorder, message", [
    (at(12), at(12, 10), None, "must end by"),
    (at(11, 30), at(13), None, "on the hour.* or left out to run to now"),
    (None, at(12, 1), None, "--recorder-db"),
])
def test_refuses_a_period_it_cant_restate(level, tmp_path, period_end, now, recorder, message):
    with pytest.raises(RemapError, match=message):
        run_remap(level, tmp_path, period_end, now, recorder=recorder)


def test_hours_that_start_at_half_past_in_the_time_zone_are_remapped(level, tmp_path):
    india = ZoneInfo("Asia/Kolkata")
    run_remap(level, tmp_path, datetime(2026, 11, 27, 16, 30, tzinfo=india), write=True)
    assert column(level, "sensor.level", "mean") == [180.0, 140.0, 50.0]

    with pytest.raises(RemapError, match="end must be on the hour in UTC"):
        run_remap(level, tmp_path, datetime(2026, 11, 27, 16, tzinfo=india))


def test_a_sum_named_twice_is_scaled_once(level, tmp_path):
    with HomeAssistantClient.connect(level.url, "valid-token") as client:
        result = remap(client, DOUBLE, "sensor.level", at(9), at(12), sums=["sensor.used"] * 2, clock=lambda: at(13))
    assert [write.statistic_id for write in result.writes] == ["sensor.level", "sensor.used"]


def test_refuses_a_circular_mean(level):
    level.add_statistic(LEVEL | {"statistic_id": "sensor.direction", "mean_type": 2}, [])
    with HomeAssistantClient.connect(level.url, "valid-token") as client, pytest.raises(RemapError, match="circular"):
        remap(client, DOUBLE, "sensor.direction", at(9), at(12), clock=lambda: at(13))


def test_refuses_a_sum_without_a_sum(level, tmp_path):
    with HomeAssistantClient.connect(level.url, "valid-token") as client, pytest.raises(RemapError, match="no sum"):
        remap(client, DOUBLE, "sensor.level", at(9), at(12), sums=["sensor.level"], clock=lambda: at(13))


@pytest.fixture
def recorder(tmp_path):
    """The recorder holding the last hour's 5-minute rows, and some states of the level and another sensor."""
    return make_recorder(
        tmp_path / "home-assistant_v2.db",
        [("sensor.level", at(10, 30).timestamp(), "60"), ("sensor.level", at(11).timestamp(), "unavailable"),
         ("sensor.level", at(12, 0, 30).timestamp(), "50"), ("sensor.other", at(12, 0, 30).timestamp(), "50"),
         ("sensor.level", at(12, 1, 30).timestamp(), "45")],
        [("sensor.level", at(11, 50).timestamp(), 50.0, 50.0, 50.0, None, None),
         ("sensor.level", at(11, 55).timestamp(), 50.0, 50.0, 50.0, None, None),
         ("sensor.used", at(11, 50).timestamp(), None, None, None, 45.0, 45.0),
         ("sensor.used", at(11, 55).timestamp(), None, None, None, 50.0, 50.0)],
    )


def recorded(path):
    states, rows = recorded_whole(path)
    return [(state["state"],) for state in states], [(row["mean"], row["sum"]) for row in rows]


def test_a_period_to_now_restates_states_and_5_minute_rows_that_meet_the_hourly_rows(level, tmp_path, recorder):
    result = run_remap(level, tmp_path, None, at(12, 1), recorder=recorder, write=True)
    states, five_minute_rows = recorded(recorder)
    # The 12:01:30 state came after the cutoff, and another entity's state isn't touched
    assert states == [("120.0",), ("unavailable",), ("100.0",), ("50",), ("45",)]
    # The used total's 11:55 row meets the 11:00 hourly row's new sum, 100
    assert five_minute_rows == [(100.0, None), (100.0, None), (None, 90.0), (None, 100.0)]
    assert column(level, "sensor.used", "sum") == [0.0, 40.0, 80.0, 100.0]
    assert not level.sum_adjustments
    assert result.recorder_seconds is not None and all(
        "recorder" in saved_backup(tmp_path, w.backup_id) for w in result.writes
    )


def test_undo_of_a_period_to_now_needs_the_recorder_and_puts_it_back(level, tmp_path, recorder):
    before = recorded(recorder)
    result = run_remap(level, tmp_path, None, at(12, 1), recorder=recorder, write=True)
    with pytest.raises(UndoError, match="recorder"):
        run_undo(level, tmp_path, result.writes[0].backup_id)
    for write in result.writes:
        run_undo(level, tmp_path, write.backup_id, recorder)
    assert recorded(recorder) == before
    assert column(level, "sensor.level", "mean") == [90.0, 70.0, 50.0]


@pytest.mark.parametrize("now", [at(12, 0, 5), at(12, 3, 30)])
def test_a_period_to_now_is_written_only_between_the_recorders_compiles(level, tmp_path, recorder, now):
    with pytest.raises(RewriteError, match="5-minute boundary"):
        run_remap(level, tmp_path, None, now, recorder=recorder, write=True)
    assert not level.imports


def test_a_remap_refused_after_its_backups_isnt_logged(level, tmp_path, recorder):
    backups = tmp_path / "backups.jsonl"

    def clock():
        return at(12, 4) if backups.exists() and backups.stat().st_size else at(12, 1)

    with HomeAssistantClient.connect(level.url, "valid-token") as client, backups.open("w", buffering=1) as backup, \
            pytest.raises(RewriteError, match="5-minute boundary"):
        remap(
            client, DOUBLE, "sensor.level", at(9), sums=["sensor.used"], recorder=recorder, write=True,
            backup=backup, log_file=tmp_path / "rewrites.jsonl", clock=clock,
        )
    assert backups.read_text() and not (tmp_path / "rewrites.jsonl").exists()


def test_waits_for_a_write_window_with_time_left_in_it():
    assert seconds_until_write_window(at(12, 0, 30)) == 0
    assert seconds_until_write_window(at(12, 0, 5)) == 15
    assert seconds_until_write_window(at(12, 2, 30)) == 170


def test_undo_reads_backups_in_the_first_remaps_format(tmp_path, recorder):
    """The first remaps backed up [state_id, state] and [id, mean, min, max, sum] only: the rest is left as is."""
    database = sqlite3.connect(recorder)
    database.execute("update states set state = '1' where state_id = 1")
    database.execute("update statistics_short_term set mean = 1, sum = 2 where id in (1, 3)")
    database.commit()
    saved = {
        "statistic_id": "sensor.level", "cutoff": "2026-11-27T12:01:00+00:00",
        "states": [[1, "60"]], "five_minute_rows": [[1, 50.0, 50.0, 50.0, None], [3, None, None, None, 45.0]],
    }
    restore_first_format(RecorderDatabase(recorder), saved)
    states, rows = recorded(recorder)
    assert states[0] == ("60",)
    assert (rows[0], rows[2]) == ((50.0, None), (None, 45.0))
    assert database.execute("select metadata_id, start_ts, created_ts from statistics_short_term where id = 3").fetchone() == (
        3, at(11, 50).timestamp(), at(11, 50).timestamp() + 310
    )
