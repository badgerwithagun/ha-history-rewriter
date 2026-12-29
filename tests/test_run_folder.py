"""Runs written in one transaction, on a database no Home Assistant has open."""

import dataclasses
import json
import shutil
import sqlite3
import time
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from history_rewriter import run_folder as run_folder_module
from history_rewriter.ha_history_rewriter.backup import (
    UnreadableFileError, UnsupportedStatisticError, export_statistic, read_backups, write_backup,
)
from history_rewriter.ha_history_rewriter.rewrite import ReplayedStates, RewriteError, RewritePlan, StatisticPlan
from history_rewriter.run_folder import RunFolder
from history_rewriter.session_writer import RecorderSessions
from recorder_tables import make_recorder, recorded
from test_backtest import utc

NINE, TEN, ELEVEN = (utc(2026, 11, 27, hour) for hour in (9, 10, 11))
FIVE_PAST_ELEVEN, HALF_PAST_ELEVEN = ELEVEN + timedelta(minutes=5), ELEVEN + timedelta(minutes=30)
HOURS = [NINE + timedelta(hours=age) for age in range(3)]
ENERGY = "sensor.energy"
CALLING = "binary_sensor.calling"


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
    return run_folder(database, tmp_path)


def run_folder(database, tmp_path):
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


def test_a_rewrite_of_rows_compiled_as_it_was_made_can_be_undone_after_a_crash(runs, database, tmp_path):
    plan = plan_that_keeps_the_hourly_sums()
    same_states = dataclasses.replace(plan.replayed_states, timeline=[(NINE, 1.0), (ELEVEN, 2.1)])
    name, _ = runs.rewrite(dataclasses.replace(plan, replayed_states=same_states))
    die_around_the_commit(tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute("update statistics_short_term set created_ts = ?", (time.time() + 5,))

    runs.undo(name)

    assert logged_actions(tmp_path)[:2] == ["committing", "rewrite"]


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


TWELVE = ELEVEN + timedelta(hours=1)
META_COLUMNS = "id, statistic_id, source, unit_of_measurement, unit_class, mean_type, has_mean, has_sum, name"


def statistic_meta(database, statistic_id=ENERGY):
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    row = connection.execute(f"select {META_COLUMNS} from statistics_meta where statistic_id = ?", (statistic_id,)).fetchone()
    return None if row is None else dict(row)


def statistic_rows(database, statistic_id=ENERGY):
    """Its hourly and 5-minute rows, as (id, start_ts, sum), under its ID now."""
    connection = sqlite3.connect(database)
    return [
        connection.execute(
            f"select r.id, r.start_ts, round(r.sum, 9) from {table} r join statistics_meta m on m.id = r.metadata_id"
            " where m.statistic_id = ? order by r.start_ts", (statistic_id,),
        ).fetchall()
        for table in ("statistics", "statistics_short_term")
    ]


def delete_statistic(database, statistic_id=ENERGY):
    """As Home Assistant's recorder/clear_statistics does: its rows go with it."""
    connection = sqlite3.connect(database)
    connection.execute("pragma foreign_keys = on")
    connection.execute("delete from statistics_meta where statistic_id = ?", (statistic_id,))
    connection.commit()


@pytest.fixture
def energy_meta(database):
    with sqlite3.connect(database) as connection:
        connection.execute("update statistics_meta set unit_class = 'energy', name = 'Energy'")
    return statistic_meta(database)


def test_a_deleted_statistic_is_restored_with_its_metadata_id_and_rows(runs, database, energy_meta):
    exported, _ = runs.export(ENERGY, NINE, TWELVE)
    before = statistic_rows(database), recorded(database)[0]
    delete_statistic(database)

    runs.restore(exported)

    assert statistic_meta(database) == energy_meta
    assert (statistic_rows(database), recorded(database)[0]) == before


def test_a_backup_from_before_unit_class_was_saved_restores_the_class_of_its_unit(runs, database, energy_meta, tmp_path):
    exported, _ = runs.export(ENERGY, NINE, TWELVE)
    path = tmp_path / "runs" / exported
    backup = json.loads(path.read_text())
    del backup["metadata"]["unit_class"]
    path.write_text(json.dumps(backup))
    delete_statistic(database)

    runs.restore(exported)

    assert statistic_meta(database)["unit_class"] == "energy"


def test_a_deleted_statistic_whose_ids_others_have_taken_gets_new_ones(runs, database, energy_meta):
    exported, _ = runs.export(ENERGY, NINE, TWELVE)
    hours, five_minute_rows = statistic_rows(database)
    delete_statistic(database)
    other_id = statistic_meta(database, "sensor.other")["id"]
    with sqlite3.connect(database) as connection:
        # As SQLite gives them out again: the deleted statistic's ID, and its newest 5-minute row's
        connection.execute("insert into statistics_meta (id, statistic_id) values (?, 'sensor.newcomer')", (energy_meta["id"],))
        connection.execute(
            "insert into statistics_short_term (id, metadata_id, start_ts, sum) values (?, ?, ?, 5)",
            (five_minute_rows[-1][0], other_id, TWELVE.timestamp()),
        )

    runs.restore(exported)

    restored = statistic_meta(database)
    assert restored == energy_meta | {"id": restored["id"]}
    assert restored["id"] not in (energy_meta["id"], other_id)
    restored_hours, restored_five_minute_rows = statistic_rows(database)
    assert [row[1:] for row in restored_hours] == [row[1:] for row in hours]
    assert [row[1:] for row in restored_five_minute_rows] == [row[1:] for row in five_minute_rows]
    assert statistic_rows(database, "sensor.other") == [[], [(five_minute_rows[-1][0], TWELVE.timestamp(), 5.0)]]


def test_a_backup_moved_to_a_sensor_with_no_statistics_doesnt_add_one(runs, database, tmp_path):
    exported, _ = runs.export(ENERGY, NINE, TWELVE)
    path = tmp_path / "runs" / exported
    path.write_text(path.read_text().replace(f'"{ENERGY}"', '"sensor.new_energy"'))

    with pytest.raises(RewriteError, match=f"states are {ENERGY}'s: it was moved"):
        runs.restore(exported)

    assert statistic_meta(database, "sensor.new_energy") is None


def test_restoring_what_a_restore_of_a_deleted_statistic_replaced_deletes_it_again(runs, database, energy_meta, tmp_path):
    exported, _ = runs.export(ENERGY, NINE, TWELVE)
    delete_statistic(database)
    deleted = recorded(database)

    replaced, _ = runs.restore(exported)
    runs.restore(replaced)

    assert statistic_meta(database) is None
    assert recorded(database) == deleted
    entries = [json.loads(line) for line in (tmp_path / "runs" / "rewrites.jsonl").read_text().splitlines()]
    assert [(entry.get("statistic_added"), entry.get("statistic_deleted")) for entry in entries
            if entry["action"] == "restore"] == [(True, None), (None, True)]


def test_an_absent_backup_keeps_a_statistic_that_has_rows_outside_its_period(runs, database, energy_meta):
    exported, _ = runs.export(ENERGY, NINE, ELEVEN)
    delete_statistic(database)
    replaced, _ = runs.restore(exported)
    metadata_id = statistic_meta(database)["id"]
    with sqlite3.connect(database) as connection:
        # Compiled since the restore
        connection.execute(
            "insert into statistics (metadata_id, start_ts, state, sum) values (?, ?, 3, 3)", (metadata_id, ELEVEN.timestamp())
        )

    runs.restore(replaced)

    hours, five_minute_rows = statistic_rows(database)
    assert ([row[1:] for row in hours], five_minute_rows) == ([(ELEVEN.timestamp(), 3.0)], [])


def test_restoring_into_an_existing_statistic_keeps_its_metadata(runs, database, energy_meta):
    exported, _ = runs.export(ENERGY, NINE, TWELVE)
    with sqlite3.connect(database) as connection:
        connection.execute("update statistics_meta set name = 'Energy now', unit_class = null")

    runs.restore(exported)

    assert statistic_meta(database) == energy_meta | {"name": "Energy now", "unit_class": None}


def test_a_restore_of_a_deleted_statistic_committed_just_before_a_crash_is_logged(runs, database, tmp_path):
    exported, _ = runs.export(ENERGY, NINE, TWELVE)
    delete_statistic(database)
    runs.restore(exported)
    die_around_the_commit(tmp_path)

    runs.restore(exported)

    assert logged_actions(tmp_path)[:2] == ["committing", "restore"]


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


@pytest.fixture
def calling(tmp_path):
    """A binary sensor with states at 09:00 and 11:00 and no statistics."""
    path = make_recorder(
        tmp_path / "home-assistant_v2.db", [(CALLING, NINE.timestamp(), "on"), (CALLING, ELEVEN.timestamp(), "off")], []
    )
    with sqlite3.connect(path) as connection:
        connection.execute("delete from statistics_meta")
    return path


def states_only_backup(runs, tmp_path, edit=lambda states: states) -> str:
    """Of 09:00 to 11:00, its states passed through edit, written to the run folder."""
    with runs._sessions.read() as writer:
        backup = export_statistic(writer, CALLING, NINE, ELEVEN, writer.tables)
    backup["recorder"]["states"] = edit(backup["recorder"]["states"])
    (tmp_path / "runs").mkdir(exist_ok=True)
    with (tmp_path / "runs" / "calling.jsonl").open("w") as stream:
        write_backup(backup, stream)
    return "calling.jsonl"


def test_a_restore_that_left_no_states_before_the_periods_end_can_be_put_back(calling, tmp_path):
    runs = run_folder(calling, tmp_path)
    before = recorded(calling)[0]

    replaced, _ = runs.restore(states_only_backup(runs, tmp_path, lambda states: []))
    assert [state["state"] for state in recorded(calling)[0]] == ["off"]
    runs.restore(replaced)

    # The 11:00 state's link was cleared with the state before it, and a null link stays null
    assert recorded(calling)[0] == [before[0], before[1] | {"old_state_id": None}]


def test_a_states_only_restore_committed_just_before_a_crash_is_logged(calling, tmp_path):
    runs = run_folder(calling, tmp_path)
    runs.restore(states_only_backup(runs, tmp_path, lambda states: [state | {"state": "off"} for state in states]))
    die_around_the_commit(tmp_path)

    runs.restore(states_only_backup(runs, tmp_path))

    assert logged_actions(tmp_path)[:2] == ["committing", "restore"]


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


LEVEL, USED = "sensor.level", "sensor.used"
DOUBLE = "old,new\n0,0\n100,200\n"


@pytest.fixture
def database_of_a_level(tmp_path):
    """A level of 10, and a sum that rises by 1 every 5 minutes, compiled until 11:30."""
    starts = [NINE + timedelta(minutes=5 * i) for i in range(30)]
    path = make_recorder(
        tmp_path / "home-assistant_v2.db", [(LEVEL, NINE.timestamp(), "10"), (LEVEL, ELEVEN.timestamp(), "unavailable")],
        [(LEVEL, start.timestamp(), 10.0, 10.0, 10.0, None, None) for start in starts]
        + [(USED, start.timestamp(), None, None, None, i, i) for i, start in enumerate(starts, 1)],
    )
    with sqlite3.connect(path) as connection:
        connection.execute("update statistics_meta set source = 'recorder', unit_of_measurement = 'kWh'")
        connection.execute("update statistics_meta set mean_type = statistic_id = ?, has_sum = statistic_id = ?", (LEVEL, USED))
    compile_hour(path, NINE)
    compile_hour(path, TEN)
    set_last_compile(path, starts[-1])
    return path


def compile_hour(database, start):
    with sqlite3.connect(database) as connection:
        connection.execute(
            """insert into statistics (metadata_id, start_ts, mean, min, max, state, sum)
               select metadata_id, ?1, avg(mean), min(min), max(max), max(state), max(sum) from statistics_short_term
               where start_ts >= ?1 and start_ts < ?1 + 3600 group by metadata_id""", (start.timestamp(),),
        )


def set_last_compile(database, start):
    with sqlite3.connect(database) as connection:
        connection.execute("insert into statistics_runs (start) values (?)", (f"{start:%Y-%m-%d %H:%M:%S.%f}",))


def add_five_minute_sums(database, start, *sums):
    with sqlite3.connect(database) as connection:
        [metadata_id] = connection.execute("select id from statistics_meta where statistic_id = ?", (USED,)).fetchone()
        connection.executemany(
            "insert into statistics_short_term (metadata_id, start_ts, state, sum, created_ts) values (?, ?, ?, ?, ?)",
            [(metadata_id, (start + timedelta(minutes=5 * i)).timestamp(), total, total, time.time())
             for i, total in enumerate(sums)],
        )


def stored(database, statistic_id, column, table="statistics"):
    return [value for [value] in sqlite3.connect(database).execute(
        f"""select {column} from {table} where metadata_id = (select id from statistics_meta where statistic_id = ?)
            order by start_ts""", (statistic_id,),
    )]


@pytest.fixture
def level_runs(database_of_a_level, tmp_path):
    return run_folder(database_of_a_level, tmp_path)


def test_a_remap_to_now_converts_hours_as_far_as_the_recorder_has_compiled(level_runs, database_of_a_level):
    _, result = level_runs.remap(DOUBLE, LEVEL, None, None, [USED])

    assert result.hourly_end == ELEVEN
    assert stored(database_of_a_level, LEVEL, "mean") == [20.0, 20.0]
    assert stored(database_of_a_level, LEVEL, "mean", "statistics_short_term") == [20.0] * 30
    # The first hour's first rise isn't known, as there is no row before it
    assert stored(database_of_a_level, USED, "sum") == [12.0, 36.0]
    assert stored(database_of_a_level, USED, "sum", "statistics_short_term")[-7:] == [36.0, 38.0, 40.0, 42.0, 44.0, 46.0, 48.0]
    assert [state["state"] for state in recorded(database_of_a_level)[0]] == ["20.0", "unavailable"]


def test_undoing_a_remap_of_a_past_period_shifts_later_sums_back_once(level_runs, database_of_a_level):
    before = recorded(database_of_a_level)
    name, _ = level_runs.remap(DOUBLE, LEVEL, NINE, ELEVEN, [USED])
    assert stored(database_of_a_level, USED, "sum", "statistics_short_term")[-7:] == [36.0, 37.0, 38.0, 39.0, 40.0, 41.0, 42.0]

    level_runs.undo(name)

    assert recorded(database_of_a_level) == before
    assert stored(database_of_a_level, USED, "sum") == [12.0, 24.0]


def test_undoing_a_remap_to_now_carries_the_sums_compiled_since_on_from_the_old_ones(level_runs, database_of_a_level):
    name, _ = level_runs.remap(DOUBLE, LEVEL, NINE, None, [USED])
    add_five_minute_sums(database_of_a_level, ELEVEN + timedelta(minutes=30), *range(49, 55))
    compile_hour(database_of_a_level, ELEVEN)

    level_runs.undo(name)

    assert stored(database_of_a_level, USED, "sum") == [12.0, 24.0, 36.0]
    assert stored(database_of_a_level, USED, "sum", "statistics_short_term") == list(range(1, 37))


def test_a_remap_committed_just_before_a_crash_can_be_undone(level_runs, database_of_a_level, tmp_path):
    before = recorded(database_of_a_level)
    name, _ = level_runs.remap(DOUBLE, LEVEL, NINE, None, [USED])
    die_around_the_commit(tmp_path)

    level_runs.undo(name)

    assert recorded(database_of_a_level) == before


def test_a_remap_a_crash_kept_from_committing_isnt_undone_after_the_next_compile(
    level_runs, database_of_a_level, tmp_path
):
    untouched = tmp_path / "untouched.db"
    shutil.copy(database_of_a_level, untouched)
    name, _ = level_runs.remap(DOUBLE, LEVEL, NINE, None, [USED])
    die_around_the_commit(tmp_path)
    shutil.copy(untouched, database_of_a_level)
    add_five_minute_sums(database_of_a_level, ELEVEN + timedelta(minutes=30), 31)

    with pytest.raises(RewriteError, match="no rewrite or remap"):
        level_runs.undo(name)


def test_a_dry_run_of_a_remap_gives_the_counts_of_the_write_and_leaves_no_trace(level_runs, database_of_a_level, tmp_path):
    before = recorded(database_of_a_level)
    dry_run = level_runs.preview_remap(DOUBLE, LEVEL, NINE, ELEVEN, [USED])
    assert recorded(database_of_a_level) == before and not (tmp_path / "runs").exists()

    _, result = level_runs.remap(DOUBLE, LEVEL, NINE, ELEVEN, [USED])
    assert [dataclasses.replace(write, backup_id=None) for write in result.writes] == dry_run.writes


def test_a_backup_still_being_written_isnt_listed(level_runs):
    name, _ = level_runs.export(LEVEL)
    with level_runs._new_backup(LEVEL) as (unfinished, stream):
        stream.write('{"statistic_id"')
        stream.flush()
        assert [file.name for file in level_runs.newest(5)[0]] == [name]
    assert [file.name for file in level_runs.newest(5)[0]] == [unfinished, name]


def test_a_listed_backup_is_read_again_only_once_it_changes(level_runs, tmp_path, monkeypatch):
    reads = []
    monkeypatch.setattr(run_folder_module, "read_backups", lambda text: reads.append(text) or read_backups(text))
    name, _ = level_runs.remap(DOUBLE, LEVEL, NINE, ELEVEN, [USED])
    assert [level_runs.newest(5)[0][0].undone for _ in range(2)] == [False, False]
    assert len(reads) == 1

    level_runs.undo(name)
    reads.clear()
    [file], _ = level_runs.newest(5)
    assert (file.made_by, file.undone, reads) == ("remap", True, [])

    path = tmp_path / "runs" / name
    path.write_text(path.read_text().splitlines()[0])
    assert [len(file.statistics) for file in level_runs.newest(5)[0]] == [1]


def test_a_backup_deleted_while_the_list_is_read_is_left_out(level_runs, tmp_path, monkeypatch):
    names = [level_runs.export(LEVEL)[0] for _ in range(2)]
    list_names = level_runs._names

    def names_before_a_deletion():
        listed = list_names()
        (tmp_path / "runs" / names[1]).unlink()
        return listed

    monkeypatch.setattr(level_runs, "_names", names_before_a_deletion)
    assert [file.name for file in level_runs.newest(5)[0]] == names[:1]
