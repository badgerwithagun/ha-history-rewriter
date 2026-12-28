"""Runs written in one transaction, on a database no Home Assistant has open."""

import dataclasses
import json
import shutil
import sqlite3
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from history_rewriter.ha_history_rewriter.backup import UnreadableFileError, UnsupportedStatisticError
from history_rewriter.ha_history_rewriter.rewrite import ReplayedStates, RewriteError, RewritePlan, StatisticPlan
from history_rewriter.run_folder import RunFolder
from history_rewriter.session_writer import RecorderSessions
from recorder_tables import make_recorder, recorded
from test_backtest import utc

NINE, TEN, ELEVEN = (utc(2026, 11, 27, hour) for hour in (9, 10, 11))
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
    engine = create_engine(f"sqlite:///{database}", poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def enforce_foreign_keys_like_home_assistant(connection, _):
        connection.execute("pragma foreign_keys = on")

    return RunFolder(tmp_path / "runs", RecorderSessions(sessionmaker(engine)))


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
    with pytest.raises(IntegrityError, match="disk full"):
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


def plan_that_keeps_the_hourly_sums():
    plan = plan_to_ten_past_eleven()
    plan.target.rows = {HOURS[0]: {"state": 1.0, "sum": 1.0}, HOURS[1]: {"state": 2.0, "sum": 2.0}}
    return plan


def test_a_run_that_changed_only_states_and_5_minute_rows_before_a_crash_can_be_undone(runs, database, tmp_path):
    before = contents(database)
    name, _ = runs.rewrite(plan_that_keeps_the_hourly_sums())
    die_around_the_commit(tmp_path)

    runs.undo(name)

    states, five_minute_rows, hours = contents(database)
    assert (states, five_minute_rows, hours) == (*before[:2], pytest.approx(before[2]))


@pytest.mark.parametrize("purge, outcome", [
    ("select 1", "rolled_back"),
    ("delete from states where state_id = 1", "outcome_unknown"),
])
def test_a_run_of_only_states_and_5_minute_rows_a_crash_kept_from_committing_isnt_undone(
    runs, database, tmp_path, purge, outcome
):
    shutil.copy(database, tmp_path / "before.db")
    name, _ = runs.rewrite(plan_that_keeps_the_hourly_sums())
    die_around_the_commit(tmp_path)
    shutil.copy(tmp_path / "before.db", database)
    with sqlite3.connect(database) as connection:
        connection.execute(purge)

    with pytest.raises(RewriteError, match="no rewrite or remap"):
        runs.undo(name)

    assert logged_actions(tmp_path) == ["committing", outcome]


@pytest.mark.parametrize("cut_line", [1, 2, 3])
def test_a_log_cut_off_by_a_power_failure_is_completed_by_the_next_run(runs, database, tmp_path, cut_line):
    before = contents(database)
    name, _ = runs.rewrite(plan_to_ten_past_eleven())
    log = tmp_path / "runs" / "rewrites.jsonl"
    whole = log.read_text()
    lines = whole.splitlines(keepends=True)
    log.write_text("".join(lines[:cut_line]) + lines[cut_line][:20])

    runs.undo(name)

    assert log.read_text().startswith(whole)
    assert hourly_sums(database) == pytest.approx(before[2])


def test_an_unreadable_log_or_backup_is_named(runs, tmp_path):
    name, _ = runs.rewrite(plan_to_ten_past_eleven())
    for content in ("{", '{"statistic_id": "sensor.energy"}'):
        (tmp_path / "runs" / "broken.jsonl").write_text(content)
        with pytest.raises(UnreadableFileError, match="broken.jsonl isn't a backup"):
            runs.restore("broken.jsonl")
    log = tmp_path / "runs" / "rewrites.jsonl"
    log.write_text("spoilt\n" + log.read_text())
    with pytest.raises(UnreadableFileError, match="Line 1 of .*rewrites.jsonl"):
        runs.undo(name)


def test_a_backup_from_part_way_through_an_hour_is_restored(runs, database, tmp_path):
    exported, _ = runs.export(ENERGY, NINE, HOURS[2] + timedelta(hours=1))
    path = tmp_path / "runs" / exported
    backup = json.loads(path.read_text())
    backup["period_start"] = backup["recorder"]["start"] = (NINE + timedelta(minutes=30)).isoformat()
    backup["rows"].pop(0)
    backup["recorder"]["states"].pop(0)
    path.write_text(json.dumps(backup))
    connection = sqlite3.connect(database)
    connection.execute(
        "insert into statistics_short_term (metadata_id, start_ts, state, sum) values (1, ?, 9, 9)",
        ((NINE + timedelta(minutes=45)).timestamp(),),
    )
    connection.commit()

    runs.restore(exported)

    assert ELEVEN.timestamp() == min(row["start_ts"] for row in recorded(database)[1])
    assert hourly_sums(database) == [1.0, 2.0, 3.0]


@pytest.mark.parametrize("change", ["unit_of_measurement = 'Wh'", "mean_type = 1", "has_sum = 0"])
def test_a_statistic_whose_unit_or_kind_has_changed_isnt_restored(runs, database, change):
    exported, _ = runs.export(ENERGY, NINE, ELEVEN)
    connection = sqlite3.connect(database)
    connection.execute(f"update statistics_meta set {change} where statistic_id = ?", (ENERGY,))
    connection.commit()
    before = contents(database)

    with pytest.raises(UnsupportedStatisticError, match=change.split(" ")[0].removesuffix("_of_measurement")):
        runs.restore(exported)

    assert contents(database) == before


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


def test_states_are_restored_without_links_to_what_has_been_purged_since(runs, database):
    exported, _ = runs.export(ENERGY, TEN, HOURS[2] + timedelta(hours=1))
    connection = sqlite3.connect(database)
    connection.execute("update states set old_state_id = null, attributes_id = null")
    connection.execute("delete from states where state_id = 1")
    connection.execute("delete from state_attributes")
    connection.commit()

    runs.restore(exported)

    [state] = recorded(database)[0]
    assert (state["state"], state["old_state_id"], state["attributes_id"]) == ("2.1", None, None)


def test_what_a_restored_run_to_now_replaced_can_be_restored(runs, database):
    name, _ = runs.rewrite(plan_to_ten_past_eleven())
    rewritten = contents(database)

    replaced, _ = runs.restore(name)
    assert contents(database) != rewritten
    runs.restore(replaced)

    states, five_minute_rows, hours = contents(database)
    assert (states, five_minute_rows, hours) == (*rewritten[:2], pytest.approx(rewritten[2]))


def test_a_statistic_renamed_after_a_crash_doesnt_block_other_runs(runs, database, tmp_path):
    exported, _ = runs.export("sensor.other", NINE, ELEVEN)
    runs.rewrite(plan_to_ten_past_eleven())
    die_around_the_commit(tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute("update statistics_meta set statistic_id = 'sensor.renamed' where statistic_id = ?", (ENERGY,))

    runs.restore(exported)

    assert logged_actions(tmp_path)[:2] == ["committing", "outcome_unknown"]


def test_states_recorded_while_the_clock_stepped_back_are_restored_with_their_links(runs, database):
    connection = sqlite3.connect(database)
    connection.execute("update states set last_updated_ts = ? where state_id = 1", (HOURS[2].timestamp() + 60,))
    connection.commit()
    before = recorded(database)
    exported, _ = runs.export(ENERGY, NINE, HOURS[2] + timedelta(hours=1))

    runs.restore(exported)

    assert recorded(database) == before


def in_the_first_remaps_format(tmp_path, name):
    path = tmp_path / "runs" / name
    backup = json.loads(path.read_text())
    saved = backup["recorder"]
    backup["recorder"] = {
        "statistic_id": saved["statistic_id"], "cutoff": saved["end"],
        "states": [[state["state_id"], state["state"]] for state in saved["states"]],
        "five_minute_rows": [[row[name] for name in ("id", "mean", "min", "max", "sum")] for row in saved["five_minute_rows"]],
    }
    path.write_text(json.dumps(backup))


@pytest.fixture
def first_format_backup(runs, database, tmp_path):
    """Of history that has been changed since."""
    name, _ = runs.export(ENERGY, NINE, HOURS[2] + timedelta(hours=1))
    in_the_first_remaps_format(tmp_path, name)
    with sqlite3.connect(database) as connection:
        connection.execute("update states set state = '9'")
        connection.execute("update statistics_short_term set sum = 9")
    return name


def test_a_backup_in_the_first_remaps_format_is_restored(first_format_backup, runs, database):
    runs.restore(first_format_backup)

    states, five_minute_rows, _ = contents(database)
    assert [(state["state_id"], state["old_state_id"], state["state"]) for state in states] == [(1, None, "1.0"), (2, 1, "2.1")]
    assert [total for *_, total in five_minute_rows] == [round(1.9 + i / 10, 9) for i in range(12)]


def test_a_crash_while_restoring_the_first_remaps_format_doesnt_block_other_runs(first_format_backup, runs, tmp_path):
    runs.restore(first_format_backup)
    die_around_the_commit(tmp_path)

    runs.restore(runs.export(ENERGY, NINE, TEN)[0])

    assert logged_actions(tmp_path)[:2] == ["committing", "restore"]


def test_a_write_kept_out_by_another_leaves_the_connection_as_it_was(database):
    engine = create_engine(f"sqlite:///{database}", poolclass=StaticPool, connect_args={"timeout": 0})
    with engine.connect() as connection:
        connection.exec_driver_sql("pragma synchronous = normal")
    other = sqlite3.connect(database)
    other.execute("begin immediate")

    with pytest.raises(OperationalError, match="locked"), RecorderSessions(sessionmaker(engine)).write():
        pass

    with engine.connect() as connection:
        assert connection.exec_driver_sql("pragma synchronous").scalar() == 1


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
