"""The integration on a recorder that isn't on SQLite: only hourly statistics are changed.

RECORDER_DB_URL is an empty database to run on, as CI gives. Without it, SQLite is taken for an external database.
"""

import json
import logging
import os
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect
from sqlalchemy import insert, select

from real_home_assistant import RealHomeAssistant
from test_page import browser, choose_sensor, page, preview  # noqa: F401

TEMPLATE = """
template:
  - sensor:
      - name: Level
        unique_id: level
        unit_of_measurement: mm
        state_class: measurement
        state: "{{ states('sensor.depth') | float * 10 }}"
      - name: Energy
        unique_id: energy
        unit_of_measurement: kWh
        state_class: total_increasing
        state: "{{ states('sensor.meter') | float / 500 }}"
"""
DATABASE_URL = os.environ.get("RECORDER_DB_URL")
THIS_HOUR = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
HOURS = [THIS_HOUR - timedelta(hours=age) for age in range(48, 0, -1)]
RECENT = [THIS_HOUR - timedelta(minutes=5 * age) for age in range(60, 0, -1)]
LEVEL, ENERGY = "sensor.level", "sensor.energy"
END = HOURS[-6]
"""Within the hours that have 5-minute rows."""


@pytest.fixture(scope="module")
def setup_log():
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    logger = logging.getLogger("custom_components.history_rewriter")
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


@pytest.fixture(scope="module")
def home_assistant(tmp_path_factory, setup_log):
    config_dir = tmp_path_factory.mktemp("config")
    (config_dir / "configuration.yaml").write_text(TEMPLATE)
    (config_dir / ".storage").mkdir()
    (config_dir / ".storage" / "onboarding").write_text(json.dumps({
        "version": 4, "minor_version": 1, "key": "onboarding",
        "data": {"done": ["user", "core_config", "analytics", "integration"]},
    }))
    recorder = {"db_url": DATABASE_URL} if DATABASE_URL else None
    with (
        RealHomeAssistant(config_dir, time_zone="Asia/Tokyo", recorder=recorder) as home_assistant,
        pytest.MonkeyPatch.context() as patches,
    ):
        if not DATABASE_URL:
            take_sqlite_for_external(home_assistant, patches)
        home_assistant.add_statistic("sensor.depth", "cm", {hour: 50.0 + i for i, hour in enumerate(HOURS)})
        home_assistant.add_statistic(LEVEL, "mm", {hour: 1.0 for hour in HOURS})
        home_assistant.add_total("sensor.meter", "Wh", {hour: 1000.0 * i for i, hour in enumerate(HOURS, 1)})
        home_assistant.add_total(ENERGY, "kWh", {hour: 1.0 * i for i, hour in enumerate(HOURS, 1)})
        home_assistant.record_states(LEVEL, {at: str(float(i)) for i, at in enumerate(RECENT)})
        add_five_minute_rows(home_assistant)
        home_assistant.run(set_up_template_sensors(home_assistant.hass))
        path = "/api/config/config_entries/flow"
        _, form = home_assistant.request(path, {"handler": "history_rewriter"}, home_assistant.admin_token)
        home_assistant.request(f"{path}/{json.loads(form)['flow_id']}", {}, home_assistant.admin_token)
        yield home_assistant


def take_sqlite_for_external(home_assistant, patches):
    from custom_components.history_rewriter import session_writer
    from homeassistant.components.recorder import get_instance

    patches.setitem(vars(get_instance(home_assistant.hass)), "dialect_name", "postgresql")
    patches.setattr(session_writer, "_is_sqlite", lambda session: False)


async def set_up_template_sensors(hass):
    import yaml
    from homeassistant.helpers import entity_registry
    from homeassistant.setup import async_setup_component

    # Else the template sensor is named sensor.level_2
    hass.states.async_remove(LEVEL)
    hass.states.async_set("sensor.depth", "97")
    hass.states.async_set("sensor.meter", "48000")
    assert await async_setup_component(hass, "template", yaml.safe_load(TEMPLATE))
    await hass.async_block_till_done()
    registry = entity_registry.async_get(hass)
    await registry._store.async_save(registry._data_to_save())


def in_session(home_assistant, work):
    from homeassistant.components.recorder import get_instance
    from homeassistant.helpers.recorder import session_scope

    def run():
        with session_scope(hass=home_assistant.hass) as session:
            return work(session)

    async def in_executor():
        return await get_instance(home_assistant.hass).async_add_executor_job(run)

    return home_assistant.run(in_executor())


def add_five_minute_rows(home_assistant):
    from homeassistant.components.recorder.db_schema import StatisticsMeta, StatisticsShortTerm

    def add(session):
        ids = dict(session.execute(select(StatisticsMeta.statistic_id, StatisticsMeta.id)).tuples().all())
        session.execute(insert(StatisticsShortTerm.__table__), [
            {"metadata_id": ids[statistic_id], "start_ts": at.timestamp(), "created_ts": at.timestamp() + 310, **values}
            for i, at in enumerate(RECENT)
            for statistic_id, values in (
                (LEVEL, {"mean": 1.0, "min": 1.0, "max": 1.0, "state": None, "sum": None}),
                (ENERGY, {"mean": None, "min": None, "max": None, "state": 43 + (i + 1) / 12, "sum": 43 + (i + 1) / 12}),
            )
        ])

    in_session(home_assistant, add)


def commit(home_assistant):
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.tasks import CommitTask

    async def queued():
        recorder = get_instance(home_assistant.hass)
        recorder.queue_task(CommitTask())
        await recorder.async_block_till_done()

    home_assistant.run(queued())


def rows(home_assistant, statistic_id, model_name, column) -> dict[float, float]:
    from homeassistant.components.recorder import db_schema

    model = getattr(db_schema, model_name)
    query = (
        select(model.start_ts, getattr(model, column)).join(
            db_schema.StatisticsMeta, db_schema.StatisticsMeta.id == model.metadata_id
        ).where(db_schema.StatisticsMeta.statistic_id == statistic_id).order_by(model.start_ts)
    )
    return in_session(home_assistant, lambda session: dict(session.execute(query).tuples().all()))


def hourly(home_assistant, statistic_id, column="mean"):
    return rows(home_assistant, statistic_id, "Statistics", column)


def five_minutes(home_assistant, statistic_id, column="mean"):
    return rows(home_assistant, statistic_id, "StatisticsShortTerm", column)


def recorded_states(home_assistant):
    from homeassistant.components.recorder.db_schema import States

    query = select(States.state_id, States.old_state_id, States.state).order_by(States.state_id)
    return in_session(home_assistant, lambda session: [tuple(row) for row in session.execute(query)])


def everything(home_assistant):
    return [
        *(read(home_assistant, statistic_id, column) for read in (hourly, five_minutes)
          for statistic_id, column in ((LEVEL, "mean"), (LEVEL, "min"), (ENERGY, "state"), (ENERGY, "sum"))),
        recorded_states(home_assistant),
    ]


def assert_put_back(home_assistant, before):
    *statistics, states = everything(home_assistant)
    # A sum shifted there and back can differ in its last digit
    assert statistics == [pytest.approx(old) for old in before[:-1]]
    assert states == before[-1]


def run(home_assistant, action, **data):
    reply = home_assistant.run_action(data, action=action)
    assert reply["success"], reply
    return reply["result"]["response"]


def error(home_assistant, action, **data):
    return home_assistant.run_action(data, action=action)["error"]["message"]


def backup_folder(home_assistant):
    return home_assistant.config_dir / "history_rewriter"


def test_setup_logs_what_is_left_out(setup_log, home_assistant):
    [warning] = [record.getMessage() for record in setup_log if record.levelno == logging.WARNING]
    assert "changes only hourly statistics" in warning
    if DATABASE_URL:
        assert ("PostgreSQL" if DATABASE_URL.startswith("postgresql") else "MariaDB") in warning


def test_a_rewrite_to_now_changes_hourly_statistics_alone_and_undo_puts_them_back(home_assistant):
    before = everything(home_assistant)
    five_minute_rows, states = five_minutes(home_assistant, LEVEL), recorded_states(home_assistant)
    dry_run = run(home_assistant, "rewrite", entity_id=LEVEL)
    assert dry_run["refusals"] == []
    assert everything(home_assistant) == before

    result = run(home_assistant, "rewrite", entity_id=LEVEL, write=True)
    [counts] = result["statistics"]
    hours = counts["hours_overwritten"]
    # The hour that has just ended may not be compiled yet
    assert hours in (47, 48) and (counts["five_minute_rows"], counts["states"]) == (0, 0)
    means = list(hourly(home_assistant, LEVEL).values())
    assert means[:hours] == [500.0 + 10 * i for i in range(hours)] and means[hours:] == [1.0] * (48 - hours)
    assert (five_minutes(home_assistant, LEVEL), recorded_states(home_assistant)) == (five_minute_rows, states)

    run(home_assistant, "undo", backup=result["backup"])
    assert_put_back(home_assistant, before)


def test_later_totals_carry_on_from_a_rewrite_in_both_kinds_of_statistics(home_assistant):
    before = everything(home_assistant)
    old_hourly, old_recent = hourly(home_assistant, ENERGY, "sum"), five_minutes(home_assistant, ENERGY, "sum")
    result = run(home_assistant, "rewrite", entity_id=ENERGY, end=END.isoformat(), write=True)

    shift = result["statistics"][0]["later_sums_shifted_by"]
    # The first hour's own rise is unknown, and counted as none
    assert shift == pytest.approx(2 * 41 - 42)
    for old, new in (
        (old_hourly, hourly(home_assistant, ENERGY, "sum")), (old_recent, five_minutes(home_assistant, ENERGY, "sum"))
    ):
        later = [start for start in old if start >= END.timestamp()]
        assert later and [new[start] for start in later] == pytest.approx([old[start] + shift for start in later])

    run(home_assistant, "undo", backup=result["backup"])
    assert_put_back(home_assistant, before)


def test_a_remap_to_now_changes_hourly_statistics_alone_and_undo_puts_them_back(home_assistant):
    before = everything(home_assistant)
    request = {"statistic_id": LEVEL, "table": "0,0\n10,20", "sums": [ENERGY]}
    assert run(home_assistant, "remap", **request)["refusals"] == []
    result = run(home_assistant, "remap", **request, write=True)

    level, energy = result["statistics"]
    assert level["hours"] == energy["hours"] >= 47
    assert not any(counts[name] for counts in (level, energy) for name in ("five_minute_rows", "states"))
    assert list(hourly(home_assistant, LEVEL).values())[:47] == [2.0] * 47
    assert recorded_states(home_assistant) == before[-1]

    run(home_assistant, "undo", backup=result["backup"])
    assert_put_back(home_assistant, before)


def test_an_export_is_restored(home_assistant):
    before = everything(home_assistant)
    exported = run(home_assistant, "export", statistic_id=LEVEL)
    assert (exported["exported"]["hours"], exported["exported"]["states"]) == (48, 0)
    run(home_assistant, "rewrite", entity_id=LEVEL, write=True)
    run(home_assistant, "restore", backup=exported["backup"])
    assert_put_back(home_assistant, before)


def test_a_deleted_statistic_is_restored_from_sqlite_whatever_its_ids_mean_here(home_assistant):
    [other_entity] = in_session(home_assistant, lambda session: states_metadata_ids(session, LEVEL))
    deleted = "sensor.deleted_too"
    home_assistant.add_statistic(deleted, "mm", {hour: 5.0 for hour in HOURS})
    commit(home_assistant)
    before = hourly(home_assistant, deleted)
    name = saved_with_states(home_assistant, "deleted.jsonl", deleted, states=[{"metadata_id": other_entity}])
    assert home_assistant.command({"type": "recorder/clear_statistics", "statistic_ids": [deleted]})["success"]
    commit(home_assistant)

    run(home_assistant, "restore", backup=name)
    assert hourly(home_assistant, deleted) == before


def states_metadata_ids(session, entity_id):
    from homeassistant.components.recorder.db_schema import StatesMeta

    return session.scalars(select(StatesMeta.metadata_id).where(StatesMeta.entity_id == entity_id)).all()


def saved_with_states(home_assistant, name, statistic_id=LEVEL, states=(), **changes):
    """An export as SQLite gives it, in the backup folder."""
    exported = run(home_assistant, "export", statistic_id=statistic_id)["backup"]
    backup = json.loads((backup_folder(home_assistant) / exported).read_text())
    backup["recorder"] = {
        "statistic_id": statistic_id, "start": backup["period_start"], "end": backup["period_end"],
        "five_minute_rows": [], "states": list(states),
    }
    (backup_folder(home_assistant) / name).write_text(json.dumps(backup | changes))
    return name


def test_a_backup_made_on_sqlite_is_restored_without_its_states(home_assistant):
    before = everything(home_assistant)
    name = saved_with_states(home_assistant, "from_sqlite.jsonl")
    run(home_assistant, "rewrite", entity_id=LEVEL, write=True)
    assert "restore it instead" in error(home_assistant, "undo", backup=name)
    run(home_assistant, "restore", backup=name)
    assert_put_back(home_assistant, before)


def test_a_deleted_statistic_is_restored_and_can_be_taken_back(home_assistant):
    deleted = "sensor.deleted"
    home_assistant.add_statistic(deleted, "mm", {hour: 5.0 for hour in HOURS})
    commit(home_assistant)
    before = hourly(home_assistant, deleted)
    assert len(before) == 48
    exported = run(home_assistant, "export", statistic_id=deleted)["backup"]
    assert home_assistant.command({"type": "recorder/clear_statistics", "statistic_ids": [deleted]})["success"]
    commit(home_assistant)
    assert hourly(home_assistant, deleted) == {}

    replaced = run(home_assistant, "restore", backup=exported)["replaced"]
    assert hourly(home_assistant, deleted) == before
    run(home_assistant, "restore", backup=replaced)
    assert hourly(home_assistant, deleted) == {}


def test_a_backup_of_states_alone_is_refused(home_assistant):
    before = everything(home_assistant)
    name = saved_with_states(home_assistant, "states_only.jsonl", metadata=None, rows=[])
    assert "holds only recorded states" in error(home_assistant, "restore", backup=name)
    assert_put_back(home_assistant, before)


def test_the_page_warns_on_every_tab_and_still_writes(home_assistant, page):  # noqa: F811
    warning = page.get_by_text("changes only hourly statistics")
    for tab in ("Remap", "Backups", "Recalculate"):
        page.get_by_role("tab", name=tab).click()
        expect(warning).to_be_visible()
    choose_sensor(page, "Level")
    preview(page, "Level")
    page.locator("#write").click()
    page.locator("#confirm").click()
    expect(page.get_by_text("The history of Level is written.")).to_be_visible()
    page.locator("#undo").click()
    expect(page.get_by_text("Undone: the history is back as it was.")).to_be_visible()
