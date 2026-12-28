import sqlite3
from datetime import datetime, timezone

import pytest

from ha_history_rewriter import HomeAssistantClient
from ha_history_rewriter.backup import export_statistic, restore
from ha_history_rewriter.reader import UnknownStatisticError
from ha_history_rewriter.recorder import RecorderError, Snapshot
from ha_history_rewriter.recorder_database import RecorderDatabase
from ha_history_rewriter.spook_writer import SpookWriter, wait_until_cleared
from ha_history_rewriter.rewrite import RewriteError, UndoError
from recorder_tables import clear_like_home_assistant, make_recorder, recorded
from test_backtest import hourly, measurement, utc
from test_rewrite import (
    KILOWATT_HOURS_TEMPLATE,
    MILLIMETRES_TEMPLATE,
    energy_from_nine,
    kilowatt_hours_from_eight,
    run_rewrite,
    run_undo,
    saved_backup,
    stored_means,
    stored_totals,
)

MILLIMETRES, OTHER = 1, 2


def at(hour, minute=0, second=0):
    return utc(2026, 11, 27, hour, minute, second).timestamp()


def states_of(path, metadata_id):
    return sorted((state["last_updated_ts"], state["state"]) for state in recorded(path)[0]
                  if state["metadata_id"] == metadata_id)


def rows_of(path, metadata_id, *fields):
    return {row["start_ts"]: tuple(row[name] for name in fields) for row in recorded(path)[1]
            if row["metadata_id"] == metadata_id}


@pytest.fixture
def millimetres(home_assistant, tmp_path):
    """Distance in metres, recorded from 08:50, so 09:00 and 10:00 replay from states; millimetres, its template.

    The recorder holds a few of millimetres' states and 5-minute rows, and another sensor's.
    """
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.9, 0.9))
    home_assistant.add_history("sensor.distance", [
        ("2026-11-27T08:50:00+00:00", "0.5"), ("2026-11-27T09:15:00+00:00", "0.6"),
        ("2026-11-27T09:45:00+00:00", "0.4"), ("2026-11-27T10:30:00+00:00", "0.7"),
    ])
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(1.0, 1.0))
    path = make_recorder(
        tmp_path / "home-assistant_v2.db",
        [("sensor.distance_millimetres", at(8, 30), "1"), ("sensor.distance_millimetres", at(9, 15, 1), "2"),
         ("sensor.other", at(9, 50), "5"), ("sensor.distance_millimetres", at(10, 30, 1), "3")],
        [("sensor.distance_millimetres", at(9, 10), 1.0, 1.0, 1.0, None, None),
         ("sensor.other", at(9, 15), 5.0, 5.0, 5.0, None, None)],
    )
    clear_like_home_assistant(home_assistant, path)
    return path


def rewrite_millimetres(home_assistant, tmp_path, recorder, **options):
    return run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 11),
        recorder=recorder, **options,
    )


def test_a_rewrite_leaves_the_replays_5_minute_rows_and_states_in_the_hours_replayed_from_states(
    home_assistant, tmp_path, millimetres
):
    result = rewrite_millimetres(home_assistant, tmp_path, millimetres, write=True)
    rows = rows_of(millimetres, MILLIMETRES, "mean", "min", "max")
    # Every 5 minutes of 09:00 to 11:00 has a row: the one that was there and the 23 that weren't. At 09:15 the
    # distance changes to 0.6 as the period starts, so the 500 carried in is its minimum for no time, as the
    # recorder counts it
    assert len(rows) == 24
    assert [rows[at(9, minute)] for minute in (0, 10, 15, 20)] == [
        (500.0, 500.0, 500.0), (500.0, 500.0, 500.0), (600.0, 500.0, 600.0), (600.0, 600.0, 600.0)
    ]
    assert rows[at(10, 30)] == (700.0, 400.0, 700.0)
    # A state at each change; the 08:30 one, before the period, and another entity's are left alone
    assert states_of(millimetres, MILLIMETRES) == [
        (at(8, 30), "1"), (at(9), "500.0"), (at(9, 15), "600.0"), (at(9, 45), "400.0"), (at(10, 30), "700.0")
    ]
    assert states_of(millimetres, OTHER) == [(at(9, 50), "5")]
    assert rows_of(millimetres, OTHER, "mean") == {at(9, 15): (5.0,)}
    assert (result.five_minute_rows, result.states, result.recorder_seconds is not None) == (24, 4, True)
    assert "recorder" in saved_backup(tmp_path, result.backup_id)


def test_new_states_take_the_entitys_attributes_and_dont_repeat_the_state_before(home_assistant, tmp_path, millimetres):
    database = sqlite3.connect(millimetres)
    database.execute("update states set state = '500.0' where state_id = 1")
    database.commit()
    rewrite_millimetres(home_assistant, tmp_path, millimetres, write=True)
    states = sorted((state for state in recorded(millimetres)[0] if state["metadata_id"] == MILLIMETRES),
                    key=lambda state: state["last_updated_ts"])
    assert [state["state"] for state in states] == ["500.0", "600.0", "400.0", "700.0"]
    assert {(state["attributes_id"], state["origin_idx"]) for state in states} == {(7, 0)}


def test_a_dry_run_counts_what_it_would_write_and_changes_nothing(home_assistant, tmp_path, millimetres):
    before = recorded(millimetres)
    result = rewrite_millimetres(home_assistant, tmp_path, millimetres)
    assert (result.five_minute_rows, result.states, result.backup_id) == (24, 4, None)
    assert recorded(millimetres) == before


def test_undo_needs_the_recorder_and_puts_back_every_row_and_state_as_it_was(home_assistant, tmp_path, millimetres):
    before = recorded(millimetres)
    result = rewrite_millimetres(home_assistant, tmp_path, millimetres, write=True)
    with pytest.raises(UndoError, match="recorder"):
        run_undo(home_assistant, tmp_path, result.backup_id)
    run_undo(home_assistant, tmp_path, result.backup_id, millimetres)
    assert recorded(millimetres) == before


def test_a_sums_5_minute_rows_follow_the_replay_and_meet_its_hourly_rows(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0)
    kilowatt_hours_from_eight(home_assistant)
    # The meter resets at 10:50, which the sum counts from 0
    home_assistant.add_history("sensor.energy_wh", [
        ("2026-11-27T08:50:00+00:00", "900"), ("2026-11-27T09:20:00+00:00", "1000"),
        ("2026-11-27T09:40:00+00:00", "1200"), ("2026-11-27T10:10:00+00:00", "1500"),
        ("2026-11-27T10:50:00+00:00", "100"), ("2026-11-27T10:55:00+00:00", "300"),
    ])
    path = make_recorder(tmp_path / "home-assistant_v2.db", [("sensor.energy_kwh", at(8, 30), "0.5")], [])
    clear_like_home_assistant(home_assistant, path)
    run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), utc(2026, 11, 27, 11),
        write=True, recorder=path,
    )
    rows = rows_of(path, 1, "state", "sum")
    # From 08:00's 0.5 and 9.5: up 0.7 by 09:55, then 0.3 more by 10:45, the reset's 0.1, and 0.2 by 10:55
    assert len(rows) == 24
    assert [rows[at(*time)] for time in ((9, 55), (10, 45), (10, 50), (10, 55))] == [
        (1.2, pytest.approx(10.2)), (1.5, pytest.approx(10.5)), (0.1, pytest.approx(10.6)), (0.3, pytest.approx(10.8))
    ]
    assert stored_totals(home_assistant, "sensor.energy_kwh")[9] == (1.2, 10.2)
    assert stored_totals(home_assistant, "sensor.energy_kwh")[10] == (0.3, 10.8)
    assert [state for _, state in states_of(path, 1)] == ["0.5", "0.9", "1.0", "1.2", "1.5", "0.1", "0.3"]


def test_export_and_restore_take_the_recorders_rows_and_states_too(home_assistant, tmp_path, millimetres):
    before = recorded(millimetres)
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.distance_millimetres", utc(2026, 11, 27, 9), utc(2026, 11, 27, 11),
            RecorderDatabase(millimetres),
        )
        assert backup["recorder"]["states"]
        database = sqlite3.connect(millimetres)
        database.execute("delete from states where state_id = 2")
        database.execute("update statistics_short_term set mean = 9 where id = 1")
        database.commit()
        restore(SpookWriter(client, millimetres), backup)
    assert recorded(millimetres) == before


@pytest.fixture
def calling(tmp_path):
    """A binary sensor's recorded states, with no statistics: off, a false on from 09:06 to 09:07, off again."""
    return make_recorder(
        tmp_path / "home-assistant_v2.db",
        [("binary_sensor.calling", at(8, 30), "off"), ("binary_sensor.calling", at(9, 6, 44), "on"),
         ("binary_sensor.calling", at(9, 7, 10), "off"), ("binary_sensor.calling", at(10, 30), "on")],
        [],
    )


def export_calling(client, calling, tables=True):
    return export_statistic(
        client, "binary_sensor.calling", utc(2026, 11, 27, 9), utc(2026, 11, 27, 10),
        RecorderDatabase(calling) if tables else None,
    )


def test_an_entity_without_statistics_is_exported_with_its_recorded_states_alone(home_assistant, calling):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
    assert backup["metadata"] is None
    assert backup["rows"] == []
    assert [state["state"] for state in backup["recorder"]["states"]] == ["on", "off"]


def test_a_states_only_backup_restores_the_states_as_they_were(home_assistant, calling):
    before = recorded(calling)
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
        database = sqlite3.connect(calling)
        database.execute("delete from states where state_id in (2, 3)")
        database.commit()
        log_entry = restore(SpookWriter(client, calling), backup)
    assert recorded(calling) == before
    assert log_entry["states_only"] is True
    assert log_entry["row_count"] == 0


def test_an_edited_states_only_backup_removes_a_false_change(home_assistant, calling):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
        backup["recorder"]["states"] = []
        restore(SpookWriter(client, calling), backup)
    assert states_of(calling, 1) == [(at(8, 30), "off"), (at(10, 30), "on")]
    states = {state["state_id"]: state for state in recorded(calling)[0]}
    assert states[4]["old_state_id"] == 1


def test_undoing_an_edit_that_removed_every_state_in_the_period_links_the_next_state_back(home_assistant, calling):
    before = recorded(calling)
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
        edited = backup | {"recorder": backup["recorder"] | {"states": []}}
        restore(SpookWriter(client, calling), edited)
        restore(SpookWriter(client, calling), backup)
    assert recorded(calling) == before


def test_a_null_link_after_the_period_stays_null(home_assistant, calling):
    """As the recorder's purge leaves it."""
    database = sqlite3.connect(calling)
    database.execute("update states set old_state_id = null where state_id = 4")
    database.commit()
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
        backup["recorder"]["states"] = backup["recorder"]["states"][:1]
        restore(SpookWriter(client, calling), backup)
    states = {state["state_id"]: state for state in recorded(calling)[0]}
    assert states[4]["old_state_id"] is None


def test_a_period_left_with_no_states_before_its_end_is_exported_while_the_entity_has_later_ones(
    home_assistant, calling
):
    database = sqlite3.connect(calling)
    database.execute("update states set old_state_id = null")
    database.execute("delete from states where state_id < 4")
    database.commit()
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
    assert backup["recorder"]["states"] == []


def test_a_state_left_out_of_a_backup_has_the_next_one_linked_to_the_one_before(home_assistant, calling):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
        backup["recorder"]["states"] = [state for state in backup["recorder"]["states"] if state["state"] != "on"]
        restore(SpookWriter(client, calling), backup)
    assert states_of(calling, 1) == [(at(8, 30), "off"), (at(9, 7, 10), "off"), (at(10, 30), "on")]
    states = {state["state_id"]: state for state in recorded(calling)[0]}
    assert states[3]["old_state_id"] == 1
    assert states[4]["old_state_id"] == 3


def test_an_entity_without_statistics_needs_the_recorder_to_export(home_assistant, calling):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        with pytest.raises(UnknownStatisticError, match="No statistics found for binary_sensor.calling"):
            export_calling(client, calling, tables=False)


def test_an_entity_with_no_statistics_or_states_isnt_exported(home_assistant, calling):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        with pytest.raises(UnknownStatisticError, match="No statistics or recorded states found for binary_sensor.other"):
            export_statistic(
                client, "binary_sensor.other", utc(2026, 11, 27, 9), utc(2026, 11, 27, 10), RecorderDatabase(calling)
            )


def test_a_states_only_backup_needs_the_recorder_to_restore(home_assistant, calling):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_calling(client, calling)
        with pytest.raises(RecorderError, match="holds only recorded states"):
            restore(SpookWriter(client, calling), backup, with_recent=False)


def test_restore_reads_the_first_remaps_format_before_home_assistant_clears_the_rows(
    home_assistant, millimetres
):
    before = recorded(millimetres)
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.distance_millimetres", utc(2026, 11, 27, 9), utc(2026, 11, 27, 11),
            RecorderDatabase(millimetres),
        )
        database = sqlite3.connect(millimetres)
        database.execute("update states set state = '99' where state_id = 2")
        database.execute("update statistics_short_term set mean = 9 where id = 1")
        database.commit()
        saved = backup["recorder"]
        backup["recorder"] = {
            "statistic_id": saved["statistic_id"], "cutoff": saved["end"],
            "states": [[state["state_id"], state["state"]] for state in saved["states"]],
            "five_minute_rows": [
                [row[name] for name in ("id", "mean", "min", "max", "sum")] for row in saved["five_minute_rows"]
            ],
        }
        restore(SpookWriter(client, millimetres), backup)
    assert recorded(millimetres) == before


def test_restore_refuses_a_backup_exported_without_the_recorder(home_assistant, tmp_path, millimetres):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(client, "sensor.distance_millimetres", utc(2026, 11, 27, 9), utc(2026, 11, 27, 11))
        with pytest.raises(RecorderError, match="without the recorder"):
            restore(SpookWriter(client, millimetres), backup)


def test_rows_arent_written_until_home_assistant_has_cleared_them(tmp_path):
    path = make_recorder(tmp_path / "home-assistant_v2.db", [], [("sensor.level", at(9), 1.0, 1.0, 1.0, None, None)])
    with pytest.raises(RecorderError, match="hadn't cleared"):
        wait_until_cleared(
            RecorderDatabase(path), "sensor.level", datetime.fromtimestamp(at(9), timezone.utc), datetime.fromtimestamp(at(10), timezone.utc),
            timeout=0,
        )


def test_only_the_whole_hours_home_assistant_clears_are_waited_for(home_assistant, tmp_path, millimetres):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        half_past = utc(2026, 11, 27, 9, 30)
        backup = export_statistic(
            client, "sensor.distance_millimetres", half_past, utc(2026, 11, 27, 11),
            RecorderDatabase(millimetres),
        )
        database = sqlite3.connect(millimetres)
        database.execute(
            "insert into statistics_short_term (metadata_id, start_ts, mean) values (?, ?, 9)", (MILLIMETRES, at(9, 40))
        )
        database.commit()
        restore(SpookWriter(client, millimetres), backup)
    assert at(9, 40) not in rows_of(millimetres, MILLIMETRES, "mean")


def test_a_run_to_now_writes_5_minute_rows_and_states_past_the_last_hour(home_assistant, tmp_path, millimetres):
    before = recorded(millimetres)
    result = run_rewrite(
        home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), None,
        write=True, recorder=millimetres, now=utc(2026, 11, 27, 11, 12),
    )
    rows = rows_of(millimetres, MILLIMETRES, "mean", "min", "max")
    # Hourly rows to 11:00, the last hour compiled; 5-minute rows to 11:10, the last 5 minutes compiled
    assert (result.period_end, result.backtest.states_end) == (utc(2026, 11, 27, 11), utc(2026, 11, 27, 11, 10))
    assert len(rows) == 26 and rows[at(11, 5)] == (700.0, 700.0, 700.0)
    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 525.0, 10: 550.0}

    run_undo(home_assistant, tmp_path, result.backup_id, millimetres)

    assert recorded(millimetres) == before


def test_a_run_to_now_shifts_later_5_minute_sums_to_carry_on_from_the_replay(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0)
    kilowatt_hours_from_eight(home_assistant)
    home_assistant.add_history("sensor.energy_wh", [
        ("2026-11-27T08:50:00+00:00", "900"), ("2026-11-27T09:20:00+00:00", "1000"),
        ("2026-11-27T10:10:00+00:00", "1500"), ("2026-11-27T10:50:00+00:00", "1600"),
    ])
    # 11:05 is replaced by the replay's; 11:10, compiled while it ran, rose 0.1 from it
    path = make_recorder(tmp_path / "home-assistant_v2.db", [("sensor.energy_kwh", at(8, 30), "0.5")], [
        ("sensor.energy_kwh", at(11, 5), None, None, None, 1.6, 11.0),
        ("sensor.energy_kwh", at(11, 10), None, None, None, 1.7, 11.1),
    ])
    clear_like_home_assistant(home_assistant, path)
    before = recorded(path)
    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), None,
        write=True, recorder=path, now=utc(2026, 11, 27, 11, 12),
    )
    rows = rows_of(path, 1, "state", "sum")
    assert rows[at(11, 5)] == (1.6, pytest.approx(10.6))
    assert rows[at(11, 10)] == (1.7, pytest.approx(10.7))

    run_undo(home_assistant, tmp_path, result.backup_id, path)

    assert rows_of(path, 1, "state", "sum") == {
        row["start_ts"]: (row["state"], pytest.approx(row["sum"])) for row in before[1] if row["metadata_id"] == 1
    }


def test_undoing_a_run_to_now_puts_back_the_hours_compiled_since(home_assistant, tmp_path):
    energy_from_nine(home_assistant, 1000.0, 1500.0)
    kilowatt_hours_from_eight(home_assistant)
    home_assistant.add_history("sensor.energy_wh", [
        ("2026-11-27T08:50:00+00:00", "900"), ("2026-11-27T10:10:00+00:00", "1500"),
    ])
    path = make_recorder(tmp_path / "home-assistant_v2.db", [("sensor.energy_kwh", at(8, 30), "0.5")], [
        ("sensor.energy_kwh", at(11, 5), None, None, None, 1.6, 11.0),
        ("sensor.energy_kwh", at(11, 10), None, None, None, 1.7, 11.1),
    ])
    clear_like_home_assistant(home_assistant, path)
    result = run_rewrite(
        home_assistant, tmp_path, KILOWATT_HOURS_TEMPLATE, utc(2026, 11, 27, 9), None,
        write=True, recorder=path, now=utc(2026, 11, 27, 11, 12),
    )
    _, new_sum = rows_of(path, 1, "state", "sum")[at(11, 10)]
    database = sqlite3.connect(path)
    database.executemany(
        "insert into statistics (metadata_id, start_ts, state, sum) values (1, ?, ?, ?)",
        [(at(11), 1.7, new_sum), (at(12), 1.9, new_sum + 0.2)],
    )
    database.commit()

    run_undo(home_assistant, tmp_path, result.backup_id, path)

    sums = [total for [total] in database.execute("select sum from statistics order by start_ts")]
    assert sums == [pytest.approx(11.1), pytest.approx(11.3)]


def test_a_run_to_now_needs_the_recorder_and_time_left_in_the_hour(home_assistant, tmp_path, millimetres):
    with pytest.raises(RewriteError, match="recorder's database"):
        run_rewrite(home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), None,
                    now=utc(2026, 11, 27, 11, 12))
    with pytest.raises(RewriteError, match="less than 10 minutes"):
        run_rewrite(home_assistant, tmp_path, MILLIMETRES_TEMPLATE, utc(2026, 11, 27, 9), None,
                    write=True, recorder=millimetres, now=utc(2026, 11, 27, 11, 52))
    assert not (tmp_path / "rewrites.jsonl").exists()


LIVE_STATE_ID = 4
"""The fixture's last state of millimetres, which Home Assistant links the entity's next state to."""


def record_next_state_like_home_assistant(path):
    database = sqlite3.connect(path)
    database.execute("pragma foreign_keys = on")
    database.execute(
        "insert into states (state, last_updated_ts, old_state_id, metadata_id) values ('9', ?, ?, ?)",
        (at(11, 30), LIVE_STATE_ID, MILLIMETRES),
    )
    database.commit()


def replace_states(path, *states, start=utc(2026, 11, 27, 9)):
    RecorderDatabase(path).replace(
        Snapshot("sensor.distance_millimetres", start, utc(2026, 11, 27, 11), [], list(states))
    )


def test_home_assistant_can_record_the_next_state_after_a_rewrite_and_after_its_undo(
    home_assistant, tmp_path, millimetres
):
    result = rewrite_millimetres(home_assistant, tmp_path, millimetres, write=True)
    after_rewrite = tmp_path / "after_rewrite.db"
    after_rewrite.write_bytes(millimetres.read_bytes())
    record_next_state_like_home_assistant(after_rewrite)

    run_undo(home_assistant, tmp_path, result.backup_id, millimetres)
    record_next_state_like_home_assistant(millimetres)


def test_a_restored_last_state_takes_the_id_of_the_last_state_it_replaces(millimetres):
    replace_states(millimetres, {"state_id": 40, "metadata_id": MILLIMETRES, "state": "7", "last_updated_ts": at(10)},
                   {"state_id": 41, "metadata_id": MILLIMETRES, "state": "8", "last_updated_ts": at(10, 15)})

    assert states_of(millimetres, MILLIMETRES) == [(at(8, 30), "1"), (at(10), "7"), (at(10, 15), "8")]
    record_next_state_like_home_assistant(millimetres)


def test_a_period_left_without_states_keeps_the_last_one_at_the_value_before_the_period(millimetres):
    replace_states(millimetres)

    assert states_of(millimetres, MILLIMETRES) == [(at(8, 30), "1"), (at(10, 30, 1), "1")]
    record_next_state_like_home_assistant(millimetres)


def test_an_entity_left_without_any_states_keeps_its_last_one(millimetres):
    replace_states(millimetres, start=utc(2026, 11, 27, 8))

    assert states_of(millimetres, MILLIMETRES) == [(at(10, 30, 1), "3")]
    record_next_state_like_home_assistant(millimetres)


def test_states_are_all_replaced_when_a_later_one_has_been_recorded(millimetres):
    record_next_state_like_home_assistant(millimetres)

    replace_states(millimetres)

    assert states_of(millimetres, MILLIMETRES) == [(at(8, 30), "1"), (at(11, 30), "9")]
