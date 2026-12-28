"""Runs written in one transaction, on a database no Home Assistant has open."""

import dataclasses
import json
import shutil
import sqlite3
from datetime import timedelta

import pytest

from ha_history_rewriter.rewrite import ReplayedStates, RewriteError, RewritePlan, StatisticPlan
from ha_history_rewriter.run_folder import RunFolder
from recorder_tables import make_recorder, recorded
from test_backtest import utc

NINE, ELEVEN = utc(2026, 11, 27, 9), utc(2026, 11, 27, 11)
FIVE_PAST_ELEVEN, HALF_PAST_ELEVEN = ELEVEN + timedelta(minutes=5), ELEVEN + timedelta(minutes=30)
HOURS = [NINE + timedelta(hours=age) for age in range(3)]
ENERGY = "sensor.energy"


@pytest.fixture
def database(tmp_path):
    """Sums of 1 to 3 by the hour from 09:00, and 5-minute rows from 11:00 on that rise by 0.1 to 3."""
    path = make_recorder(
        tmp_path / "home-assistant_v2.db", [(ENERGY, NINE.timestamp(), "1.0"), (ENERGY, ELEVEN.timestamp(), "2.1")],
        [(ENERGY, (ELEVEN + timedelta(minutes=5 * i)).timestamp(), None, None, None, 1.9 + i / 10, 1.9 + i / 10)
         for i in range(12)],
        entity_ids=["sensor.other"],
    )
    connection = sqlite3.connect(path)
    connection.execute("update statistics_meta set has_sum = 1, source = 'recorder', unit_of_measurement = 'kWh'")
    connection.executemany(
        "insert into statistics (metadata_id, start_ts, state, sum) values (1, ?, ?, ?)",
        [(hour.timestamp(), total, total) for hour, total in zip(HOURS, (1.0, 2.0, 3.0))],
    )
    connection.commit()
    return path


@pytest.fixture
def runs(database, tmp_path):
    return RunFolder(tmp_path / "runs", database, "2026.12.1")


def plan_to_ten_past_eleven():
    """Doubles the sums, as planned before the recorder compiled the hour from 11:00."""
    existing = {hour: {"start": hour.isoformat(), "state": total, "sum": total} for hour, total in zip(HOURS, (1.0, 2.0))}
    return RewritePlan(
        statistics=[StatisticPlan(
            ENERGY, NINE, ELEVEN, {HOURS[0]: {"state": 2.0, "sum": 2.0}, HOURS[1]: {"state": 4.0, "sum": 4.0}},
            True, existing, None,
        )],
        replayed_states=ReplayedStates(
            timeline=[(NINE, 2.0), (ELEVEN, 3.8)],
            five_minute_rows={ELEVEN: {"state": 3.8, "sum": 3.8}, FIVE_PAST_ELEVEN: {"state": 4.0, "sum": 4.0}},
            end=ELEVEN + timedelta(minutes=10),
        ),
        to_now=True, template_sha256="0", refusals={},
    )


def hourly_sums(database):
    return [total for [total] in sqlite3.connect(database).execute(
        "select sum from statistics where metadata_id = 1 order by start_ts"
    )]


def contents(database):
    states, five_minute_rows = recorded(database)
    return states, [(row["id"], row["start_ts"], round(row["sum"], 9)) for row in five_minute_rows], hourly_sums(database)



def logged_actions(tmp_path):
    return [json.loads(line)["action"] for line in (tmp_path / "runs" / "rewrites.jsonl").read_text().splitlines()]


def test_an_hour_compiled_while_the_replay_ran_is_restated_from_its_5_minute_rows(runs, database):
    before = contents(database)
    name, _ = runs.rewrite(plan_to_ten_past_eleven())
    # The rows from 11:10 on rose by 1 from 11:05's, 4.0 now
    assert hourly_sums(database) == [2.0, 4.0, pytest.approx(5.0)]

    runs.undo(name)

    states, five_minute_rows, hours = contents(database)
    assert (states, five_minute_rows) == before[:2]
    assert hours == pytest.approx(before[2])


def test_a_run_that_fails_leaves_no_trace(runs, database, tmp_path):
    connection = sqlite3.connect(database)
    connection.execute("create trigger full before insert on states begin select raise(abort, 'disk full'); end")
    before = contents(database)
    with pytest.raises(sqlite3.IntegrityError, match="disk full"):
        runs.rewrite(plan_to_ten_past_eleven())
    assert contents(database) == before
    assert list((tmp_path / "runs").iterdir()) == []


def die_around_the_commit(tmp_path):
    """Leaves the log as it was just before or after the commit."""
    log = tmp_path / "runs" / "rewrites.jsonl"
    log.write_text("".join(line for line in log.open() if json.loads(line)["action"] == "committing"))


def test_a_run_committed_just_before_a_crash_can_be_undone(runs, database, tmp_path):
    before = contents(database)
    name, _ = runs.rewrite(plan_to_ten_past_eleven())
    die_around_the_commit(tmp_path)

    runs.undo(name)

    assert hourly_sums(database) == pytest.approx(before[2])


def test_a_run_a_crash_kept_from_committing_isnt_undone(runs, database, tmp_path):
    shutil.copy(database, tmp_path / "before.db")
    name, _ = runs.rewrite(plan_to_ten_past_eleven())
    die_around_the_commit(tmp_path)
    shutil.copy(tmp_path / "before.db", database)
    before = contents(database)

    with pytest.raises(RewriteError, match="no rewrite or remap"):
        runs.undo(name)

    assert contents(database) == before
    assert logged_actions(tmp_path) == ["committing", "rolled_back"]


def test_a_run_goes_ahead_after_a_crash_whose_backup_has_gone(runs, tmp_path):
    name, _ = runs.rewrite(plan_to_ten_past_eleven())
    die_around_the_commit(tmp_path)
    (tmp_path / "runs" / name).unlink()
    runs.rewrite(plan_to_ten_past_eleven())
    assert logged_actions(tmp_path)[:3] == ["committing", "outcome_unknown", "committing"]


def test_a_restore_is_undone_by_restoring_what_it_replaced(runs, database):
    exported, _ = runs.export(ENERGY, NINE, ELEVEN)
    before = contents(database)
    runs.rewrite(dataclasses.replace(plan_to_ten_past_eleven(), replayed_states=None, to_now=False))
    rewritten = contents(database)

    replaced, _ = runs.restore(exported)
    assert hourly_sums(database)[:2] == before[2][:2]

    runs.restore(replaced)
    assert contents(database) == rewritten


def test_history_moved_from_another_sensor_is_restored_without_that_sensors_states(runs, database, tmp_path):
    exported, _ = runs.export(ENERGY, NINE, ELEVEN)
    moved = tmp_path / "runs" / "moved.jsonl"
    moved.write_text((tmp_path / "runs" / exported).read_text().replace(ENERGY, "sensor.other"))
    before = recorded(database)

    _, [restored] = runs.restore("moved.jsonl")

    assert len(restored["rows"]) == 2 and "recorder" not in restored
    assert recorded(database) == before


@pytest.mark.parametrize("name", ["missing.jsonl", "../home-assistant_v2.db", "rewrites.jsonl"])
def test_only_a_backup_in_the_folder_can_be_put_back(runs, name):
    exported, _ = runs.export(ENERGY, NINE, ELEVEN)
    with pytest.raises(RewriteError, match=f"no backup {name}.*newest are {exported}"):
        runs.restore(name)


def test_a_period_must_be_on_the_hour_as_restoring_part_of_one_would_lose_its_row(runs):
    with pytest.raises(RewriteError, match="on the hour"):
        runs.export(ENERGY, NINE, HALF_PAST_ELEVEN)
