"""Planning with only a reader, and applying the plan elsewhere: what the Home Assistant integration builds on."""

import dataclasses
import pickle
import subprocess
import sys

import pytest

from ha_history_rewriter import HomeAssistantClient
from ha_history_rewriter.plan_json import plan_from_json, plan_to_json
from ha_history_rewriter.recorder_database import RecorderDatabase
from ha_history_rewriter.remap import RemapError, apply_remap, plan_remap
from ha_history_rewriter.rewrite import RewriteError, apply_rewrite, plan_rewrite
from ha_history_rewriter.spook_writer import SpookWriter
from test_backtest import template_yaml, utc
from test_recorder import MILLIMETRES, millimetres, states_of  # noqa: F401
from test_remap import DOUBLE, at, column, recorder, level  # noqa: F401
from test_rewrite import MILLIMETRES_TEMPLATE, stored_means


class ReaderOnly:
    """Passes on the five read methods; anything else planning asks for is an AttributeError."""

    def __init__(self, client):
        self.get_statistics_metadata = client.get_statistics_metadata
        self.statistics_during_period = client.statistics_during_period
        self.history_during_period = client.history_during_period
        self.get_config = client.get_config
        self.get_states = client.get_states


@pytest.fixture
def client(home_assistant):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        yield client


@pytest.fixture
def files(tmp_path):
    with (tmp_path / "backups.jsonl").open("a") as backup:
        yield {"backup": backup, "log_file": tmp_path / "rewrites.jsonl"}


def sent(plan):
    return pickle.loads(pickle.dumps(plan))


def test_planning_and_the_recorder_database_dont_need_websockets():
    blocked = (
        "import sys; sys.modules['websockets'] = None; "
        "from ha_history_rewriter import backtest, config_folder, recorder, remap, rewrite"
    )
    subprocess.run([sys.executable, "-c", blocked], check=True, env={"PYTHONPATH": "src"})


def test_the_shared_steps_know_neither_front_end():
    front_ends = {f"ha_history_rewriter.{name}" for name in ("cli", "client", "spook_writer", "recorder_database")}
    loaded = (
        "import sys; from ha_history_rewriter import backup, plan_json, recorder, remap, rewrite, writer; "
        f"sys.exit(', '.join({front_ends} & sys.modules.keys()) or None)"
    )
    subprocess.run([sys.executable, "-c", loaded], check=True, env={"PYTHONPATH": "src"})


def test_a_rewrite_planned_by_a_reader_is_applied_after_being_sent(home_assistant, client, files, millimetres):  # noqa: F811
    plan = plan_rewrite(
        ReaderOnly(client), template_yaml(MILLIMETRES_TEMPLATE), utc(2026, 11, 27, 9), utc(2026, 11, 27, 11)
    )
    assert stored_means(home_assistant, "sensor.distance_millimetres") == {9: 1.0, 10: 1.0}

    received = plan_from_json(plan_to_json(plan))
    assert received == dataclasses.replace(plan, backtest=None)
    apply_rewrite(received, SpookWriter(client, millimetres), **files)

    assert stored_means(home_assistant, "sensor.distance_millimetres") == {
        hour.hour: row["mean"] for hour, row in plan.target.rows.items()
    }
    assert [state for _, state in states_of(millimetres, MILLIMETRES)][1:] == ["500.0", "600.0", "400.0", "700.0"]


def test_a_rewrite_to_now_isnt_applied_without_the_recorder(home_assistant, client, files, millimetres):  # noqa: F811
    plan = plan_rewrite(
        ReaderOnly(client), template_yaml(MILLIMETRES_TEMPLATE), utc(2026, 11, 27, 9), None,
        now=utc(2026, 11, 27, 11, 5),
    )
    with pytest.raises(RewriteError, match="recorder"):
        apply_rewrite(plan, SpookWriter(client), **files)


def test_a_remap_planned_by_a_reader_is_applied_after_being_sent(level, client, files, recorder):  # noqa: F811
    plan = plan_remap(
        ReaderOnly(client), DOUBLE, "sensor.level", at(9), at(12), sums=["sensor.used"],
        tables=RecorderDatabase(recorder), now=at(13),
    )
    assert column(level, "sensor.level", "mean") == [90.0, 70.0, 50.0]
    with pytest.raises(RemapError, match="recorder"):
        apply_remap(plan, SpookWriter(client), **files)

    apply_remap(sent(plan), SpookWriter(client, recorder), **files)

    assert column(level, "sensor.level", "mean") == [180.0, 140.0, 100.0]
    assert column(level, "sensor.used", "sum") == [0.0, 40.0, 80.0, 100.0]
