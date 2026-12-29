"""The integration's writes, on a real Home Assistant's own recorder."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from real_home_assistant import RealHomeAssistant

TEMPLATE = """
template:
  - sensor:
      - name: Level
        unit_of_measurement: mm
        state_class: measurement
        state: "{{ states('sensor.depth') | float * 10 }}"
      - name: Energy
        unit_of_measurement: kWh
        state_class: total_increasing
        state: "{{ states('sensor.meter') | float / 500 }}"
"""
THIS_HOUR = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
HOURS = [THIS_HOUR - timedelta(hours=age) for age in range(48, 0, -1)]
RECENT = [THIS_HOUR - timedelta(minutes=5 * age) for age in range(60, 0, -1)]
LEVEL, ENERGY, DAILY, COST = "sensor.level", "sensor.energy", "sensor.energy_daily", "sensor.energy_cost"


@pytest.fixture(scope="module")
def home_assistant(tmp_path_factory):
    config_dir = tmp_path_factory.mktemp("config")
    (config_dir / "configuration.yaml").write_text(TEMPLATE)
    with RealHomeAssistant(config_dir, time_zone="Europe/Lisbon") as home_assistant:
        home_assistant.add_statistic("sensor.depth", "cm", {hour: 50.0 + i for i, hour in enumerate(HOURS)})
        home_assistant.add_statistic(LEVEL, "mm", {hour: 1.0 for hour in HOURS})
        home_assistant.add_total("sensor.meter", "Wh", {hour: 1000.0 * i for i, hour in enumerate(HOURS, 1)})
        for statistic_id in (ENERGY, DAILY, COST):
            home_assistant.add_total(statistic_id, "kWh", {hour: 1.0 * i for i, hour in enumerate(HOURS, 1)})
        home_assistant.record_states("sensor.depth", {at: str(90.0 + i / 7) for i, at in enumerate(RECENT)})
        home_assistant.record_states(LEVEL, {at: str(float(i)) for i, at in enumerate(RECENT)})
        with closing(sqlite3.connect(database(home_assistant))) as connection:
            [[metadata_id]] = connection.execute("select id from statistics_meta where statistic_id = ?", (LEVEL,))
            connection.executemany(
                "insert into statistics_short_term (metadata_id, start_ts, created_ts, mean, min, max) values (?, ?, ?, ?, ?, ?)",
                [(metadata_id, at.timestamp(), at.timestamp() + 310, 1.0, 1.0, 1.0) for at in RECENT],
            )
            connection.commit()
        (config_dir / ".storage").mkdir(exist_ok=True)
        (config_dir / ".storage" / "core.entity_registry").write_text(json.dumps({"data": {"entities": []}}))
        for step in ({"handler": "history_rewriter"}, {}):
            path = "/api/config/config_entries/flow" + (f"/{flow_id}" if not step else "")
            _, reply = home_assistant.request(path, step, home_assistant.admin_token)
            flow_id = json.loads(reply)["flow_id"]
        yield home_assistant


def database(home_assistant):
    return home_assistant.config_dir / "home-assistant_v2.db"


def query(home_assistant, sql, *parameters):
    with closing(sqlite3.connect(database(home_assistant))) as connection:
        return connection.execute(sql, parameters).fetchall()


def history(home_assistant):
    """Everything stored but the hourly rows' IDs and when they were written."""
    return (
        query(home_assistant, "select * from states order by state_id"),
        query(home_assistant, "select * from statistics_short_term order by id"),
        query(home_assistant, """select metadata_id, start_ts, mean, min, max, state, sum, last_reset_ts, mean_weight
                                 from statistics order by metadata_id, start_ts"""),
        query(home_assistant, "select * from statistics_meta order by id"),
    )


def hourly(home_assistant, statistic_id, column):
    return [value for [value] in query(
        home_assistant,
        f"""select s.{column} from statistics s join statistics_meta m on m.id = s.metadata_id
            where m.statistic_id = ? order by s.start_ts""", statistic_id,
    )]


def states(home_assistant, entity_id):
    return query(
        home_assistant,
        """select state_id, old_state_id, state from states join states_meta m using (metadata_id)
           where m.entity_id = ? order by last_updated_ts""", entity_id,
    )


def commit(home_assistant):
    """What the recorder holds, so a read through another session sees it."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.tasks import CommitTask

    async def queued():
        recorder = get_instance(home_assistant.hass)
        recorder.queue_task(CommitTask())
        await recorder.async_block_till_done()

    home_assistant.run(queued())


def run(home_assistant, action, **data):
    reply = home_assistant.run_action(data, action=action)
    assert reply["success"], reply
    return reply["result"]["response"]


def error(home_assistant, action, **data):
    return home_assistant.run_action(data, action=action)["error"]["message"]


def test_a_rewrite_replaces_every_kind_of_history_and_undo_puts_it_all_back(home_assistant):
    before = history(home_assistant)
    result = run(home_assistant, "rewrite", entity_id=LEVEL, write=True)

    [counts] = result["statistics"]
    assert (result["written"], counts["hours_overwritten"], counts["states"] > 0) == (True, 48, True)
    assert hourly(home_assistant, LEVEL, "mean")[:3] == [500.0, 510.0, 520.0]
    assert states(home_assistant, LEVEL)[-1][2] == repr(float(90.0 + 59 / 7) * 10)
    assert home_assistant.request(result["chart"])[0] == 200

    home_assistant.record_states(LEVEL, {datetime.now(timezone.utc): "123"})
    *_, last_replayed, recorded_since = states(home_assistant, LEVEL)
    assert recorded_since[1:] == (last_replayed[0], "123")

    run(home_assistant, "undo", backup=result["backup"])

    after = history(home_assistant)
    assert after[0][-1][0] == recorded_since[0]
    assert (after[0][:-1], *after[1:]) == before


def test_a_failure_before_the_commit_changes_nothing_and_the_recorder_carries_on(home_assistant):
    before = history(home_assistant)
    backups = list((home_assistant.config_dir / "history_rewriter").iterdir())
    with closing(sqlite3.connect(database(home_assistant))) as connection:
        connection.execute("create trigger full before insert on states begin select raise(abort, 'disk full'); end")

    message = error(home_assistant, "rewrite", entity_id=LEVEL, write=True)

    query(home_assistant, "drop trigger full")
    assert "disk full" in message
    assert history(home_assistant) == before
    assert list((home_assistant.config_dir / "history_rewriter").iterdir()) == backups
    home_assistant.record_states(LEVEL, {datetime.now(timezone.utc): "124"})
    *_, previous, recorded_since = states(home_assistant, LEVEL)
    assert recorded_since[1:] == (previous[0], "124")


def test_a_dry_run_gives_the_counts_of_the_write(home_assistant):
    before = history(home_assistant)
    end = THIS_HOUR - timedelta(hours=3)
    dry_run = run(home_assistant, "rewrite", entity_id=LEVEL, end=end.isoformat())
    assert history(home_assistant) == before
    assert (dry_run["written"], dry_run["refusals"]) == (False, [])

    written = run(home_assistant, "rewrite", entity_id=LEVEL, end=end.isoformat(), write=True)
    assert written["statistics"] == dry_run["statistics"]
    run(home_assistant, "undo", backup=written["backup"])


def test_utility_meters_and_energy_costs_follow_the_new_sum_and_later_sums_carry_on(home_assistant):
    before = history(home_assistant)
    result = run(
        home_assistant, "rewrite", entity_id=ENERGY, end=(THIS_HOUR - timedelta(hours=10)).isoformat(),
        start=HOURS[1].isoformat(), statistics_only=True, write=True,
        utility_meters={DAILY: "daily"}, energy_costs={COST: 0.25},
    )
    assert [write["statistic_id"] for write in result["statistics"]] == [ENERGY, DAILY, COST]
    energy, daily, cost = (hourly(home_assistant, statistic_id, "sum") for statistic_id in (ENERGY, DAILY, COST))
    # The meter's Wh over 500 rises by 2 an hour, 3 in the first: the old row before the period has a state of 1
    assert [energy[i] for i in (0, 1, 2, 37, 38)] == pytest.approx([1.0, 4.0, 6.0, 76.0, 77.0])
    assert daily == pytest.approx(energy)
    assert [cost[i] for i in (0, 1, 2, 37, 38)] == pytest.approx([1.0, 1.75, 2.25, 19.75, 20.75])

    run(home_assistant, "undo", backup=result["backup"])
    after = history(home_assistant)
    assert after[:2] == before[:2]
    assert [row[6] for row in after[2]] == pytest.approx([row[6] for row in before[2]])


def test_a_restore_puts_back_an_export(home_assistant):
    before = history(home_assistant)
    exported = run(home_assistant, "export", statistic_id=LEVEL)
    assert exported["exported"]["hours"] == 48 and exported["exported"]["states"] > 0
    run(home_assistant, "rewrite", entity_id=LEVEL, end=THIS_HOUR.isoformat(), write=True)

    restored = run(home_assistant, "restore", backup=exported["backup"])

    assert restored["restored"] == [exported["exported"]]
    assert history(home_assistant) == before


def test_a_deleted_statistic_is_restored_and_restoring_what_that_replaced_deletes_it_again(home_assistant):
    deleted = "sensor.deleted"
    home_assistant.add_statistic(deleted, "°C", {hour: 20.0 for hour in HOURS})
    commit(home_assistant)
    before = history(home_assistant)
    exported = run(home_assistant, "export", statistic_id=deleted)
    assert home_assistant.command({"type": "recorder/clear_statistics", "statistic_ids": [deleted]})["success"]
    commit(home_assistant)
    assert not hourly(home_assistant, deleted, "mean")

    replaced = run(home_assistant, "restore", backup=exported["backup"])["replaced"]
    assert history(home_assistant) == before
    # The recorder caches its metadata as it imports
    home_assistant.add_statistic(deleted, "°C", {hour: 21.0 for hour in HOURS})
    run(home_assistant, "restore", backup=replaced)

    assert not query(home_assistant, "select id from statistics_meta where statistic_id = ?", deleted)
    # The recorder doesn't import under the deleted statistic's ID from its cache
    home_assistant.add_statistic(deleted, "°C", {HOURS[0]: 22.0})
    commit(home_assistant)
    assert hourly(home_assistant, deleted, "mean") == [22.0]


def test_a_remap_converts_every_kind_of_history_and_undo_puts_it_all_back(home_assistant):
    before = history(home_assistant)
    request = {"statistic_id": LEVEL, "table": "old,new\n0,0\n100,200\n", "sums": [ENERGY]}
    dry_run = run(home_assistant, "remap", **request)
    assert (dry_run["written"], dry_run["refusals"]) == (False, [])
    assert history(home_assistant) == before

    result = run(home_assistant, "remap", **request, write=True)

    level, energy = result["statistics"]
    assert (level["hours"], energy["hours"]) == (48, 48)
    assert level["five_minute_rows"] > 0 and level["states"] > 0
    assert hourly(home_assistant, LEVEL, "mean") == [2.0] * 48
    # Nothing is before the first row, so its own rise isn't known
    assert hourly(home_assistant, ENERGY, "sum") == [1.0 + 2 * i for i in range(48)]
    assert float(states(home_assistant, LEVEL)[0][2]) == 0.0 and float(states(home_assistant, LEVEL)[1][2]) == 2.0

    run(home_assistant, "undo", backup=result["backup"])
    assert history(home_assistant) == before


def test_an_untested_recorder_database_is_only_read(home_assistant):
    from homeassistant.components.recorder import get_instance

    recorder = get_instance(home_assistant.hass)
    tested_version, recorder.schema_version = recorder.schema_version, 999
    try:
        [refusal] = run(home_assistant, "rewrite", entity_id=LEVEL)["refusals"]
        assert "999" in refusal
        assert error(home_assistant, "rewrite", entity_id=LEVEL, write=True) == refusal
    finally:
        recorder.schema_version = tested_version


def test_a_dry_run_on_another_database_gives_the_replay_and_the_refusal(home_assistant, monkeypatch):
    from homeassistant.components.recorder import get_instance

    monkeypatch.setitem(vars(get_instance(home_assistant.hass)), "dialect_name", "mysql")
    result = run(home_assistant, "rewrite", entity_id=LEVEL)
    [refusal] = result["refusals"]
    assert "mysql" in refusal
    assert result["statistics"][0]["hours_overwritten"] == 48
    assert home_assistant.request(result["chart"])[0] == 200


def test_a_failure_after_the_commit_neither_fails_the_run_nor_blocks_the_next(home_assistant, monkeypatch):
    from custom_components.history_rewriter import recorder_runs

    def fail(_):
        raise RuntimeError("no cache")

    monkeypatch.setattr(recorder_runs, "get_short_term_statistics_run_cache", fail)
    before = history(home_assistant)
    end = (THIS_HOUR - timedelta(hours=3)).isoformat()
    backup = run(home_assistant, "rewrite", entity_id=LEVEL, end=end, write=True)["backup"]
    assert history(home_assistant) != before
    run(home_assistant, "undo", backup=backup)
    assert history(home_assistant) == before


def test_backups_go_in_the_folder_chosen(home_assistant, tmp_path):
    [entry] = home_assistant.hass.config_entries.async_entries("history_rewriter")
    for folder in (str(tmp_path), "history_rewriter"):
        _, reply = home_assistant.request(
            "/api/config/config_entries/options/flow", {"handler": entry.entry_id}, home_assistant.admin_token
        )
        home_assistant.request(
            f"/api/config/config_entries/options/flow/{json.loads(reply)['flow_id']}", {"folder": folder},
            home_assistant.admin_token,
        )
        backup = run(home_assistant, "export", statistic_id=LEVEL)["backup"]
        assert (home_assistant.config_dir / folder / backup).is_file()


@pytest.mark.parametrize("action, data", [
    ("rewrite", {"entity_id": LEVEL}), ("undo", {"backup": "any"}), ("export", {"statistic_id": LEVEL}),
    ("restore", {"backup": "any"}), ("remap", {"statistic_id": LEVEL, "table": "0,0\n1,2"}),
])
def test_only_an_administrator_can_run_them(home_assistant, action, data):
    assert "nauthorized" in home_assistant.run_action(data, home_assistant.user_token, action)["error"]["message"]


def test_what_a_run_refuses_is_the_actions_error(home_assistant):
    assert "no backup missing.jsonl" in error(home_assistant, "undo", backup="missing.jsonl")
    assert "sensor.unheard_of" in error(home_assistant, "export", statistic_id="sensor.unheard_of")
    assert "at least two points" in error(home_assistant, "remap", statistic_id=LEVEL, table="0,0")
    assert "follow a sum" in error(home_assistant, "rewrite", entity_id=LEVEL, utility_meters={DAILY: None})
