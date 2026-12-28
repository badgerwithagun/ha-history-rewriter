import json
import os
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path

import homeassistant
import pytest

from build_integration_zip import INTEGRATION
from real_home_assistant import RealHomeAssistant

TEMPLATE = """
template:
  - sensor:
      - name: Power
        unit_of_measurement: W
        state_class: measurement
        state: "{{ states('sensor.voltage') | float * states('input_number.current') | float }}"
      - name: Counter
        state_class: measurement
        state: "{{ now().hour }}"
"""
PROPOSED = """
- sensor:
    - name: Power
      state_class: measurement
      state: "{{ states('sensor.voltage') | float * 100 }}"
"""
THIS_HOUR = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
POWER = {"entity_id": "sensor.power"}


@pytest.fixture(scope="module")
def home_assistant(tmp_path_factory):
    config_dir = tmp_path_factory.mktemp("config")
    (config_dir / "configuration.yaml").write_text(TEMPLATE)
    with RealHomeAssistant(config_dir, time_zone="Asia/Tokyo") as home_assistant:
        hours = [THIS_HOUR - timedelta(hours=age) for age in range(48, 0, -1)]
        home_assistant.add_statistic("sensor.voltage", "V", {hour: 90.0 - i for i, hour in enumerate(hours)})
        home_assistant.add_statistic("sensor.power", "W", {hour: 900.0 for hour in hours})
        home_assistant.record_states("input_number.current", {THIS_HOUR - timedelta(hours=60): "12.5"})
        home_assistant.record_states("sensor.voltage", {
            THIS_HOUR - timedelta(minutes=5 * i): str(40.0 + i / 7) for i in range(70, 0, -1)
        })
        (config_dir / ".storage").mkdir(exist_ok=True)
        (config_dir / ".storage" / "core.entity_registry").write_text(json.dumps({"data": {"entities": []}}))
        yield home_assistant


@pytest.fixture(scope="module", autouse=True)
def set_up(home_assistant):
    assert start_config_flow(home_assistant)["type"] == "form"
    [flow] = home_assistant.hass.config_entries.flow.async_progress()
    _, reply = home_assistant.request(
        f"/api/config/config_entries/flow/{flow['flow_id']}", {}, home_assistant.admin_token
    )
    assert json.loads(reply)["type"] == "create_entry"


def start_config_flow(home_assistant) -> dict:
    status, reply = home_assistant.request(
        "/api/config/config_entries/flow", {"handler": "history_rewriter"}, home_assistant.admin_token
    )
    assert status == 200, reply
    return json.loads(reply)


def response(reply: dict) -> dict:
    assert reply["success"], reply
    return reply["result"]["response"]


def command_line(home_assistant, *options) -> str:
    return subprocess.run(
        [sys.executable, "-m", "ha_history_rewriter.cli", "--url", home_assistant.websocket_url, "backtest",
         "--sensor", "sensor.power", "--config-dir", str(home_assistant.config_dir), *options],
        check=True, capture_output=True, text=True,
        env=os.environ | {"HA_TOKEN": home_assistant.admin_token, "NO_PROXY": "127.0.0.1", "PYTHONPATH": "src"},
    ).stdout


def test_is_set_up_only_once(home_assistant):
    assert start_config_flow(home_assistant)["reason"] == "single_instance_allowed"


def test_backtest_gives_the_command_lines_summary_and_chart(home_assistant):
    result = response(home_assistant.run_action(POWER | {"end": THIS_HOUR.isoformat()}))
    period_end = ("--end", THIS_HOUR.isoformat())
    summary = json.loads(command_line(home_assistant, *period_end))
    assert result["warnings"] == summary.pop("warnings")
    assert result["summary"] == summary
    assert summary["hours_from_statistics"] > 0 and summary["hours_from_states"] > 0
    assert home_assistant.request(result["chart"]) == (200, command_line(home_assistant, *period_end, "--format", "html"))


def test_the_chart_needs_its_links_signature(home_assistant):
    chart = response(home_assistant.run_action(POWER))["chart"]
    assert home_assistant.request(chart.partition("?")[0])[0] == 401


def test_a_proposed_template_is_replayed_if_home_assistant_is_kept_from_rendering_it(home_assistant):
    proposed = POWER | {"start": (THIS_HOUR - timedelta(hours=48)).isoformat(), "statistics_only": True}
    refused = home_assistant.run_action(proposed | {"template": PROPOSED.replace("| float", "| float(0)")})
    assert "{% raw %}" in refused["error"]["message"]

    result = response(home_assistant.run_action(proposed | {"template": f"{{% raw %}}{PROPOSED}{{% endraw %}}"}))
    assert result["summary"]["max_absolute_difference"] == pytest.approx(100 * 90 - 900)


def test_times_without_an_offset_are_in_home_assistants_time_zone(home_assistant):
    def in_tokyo(at: datetime) -> str:
        return (at + timedelta(hours=9)).replace(tzinfo=None).isoformat()

    start, changed = THIS_HOUR - timedelta(hours=40), THIS_HOUR - timedelta(hours=30)
    summary = response(home_assistant.run_action(POWER | {
        "start": in_tokyo(start), "end": in_tokyo(THIS_HOUR - timedelta(hours=20)),
        "settings": [
            {"until": in_tokyo(changed), "input_number.current": 10},
            {"from": in_tokyo(changed), "input_number.current": 11},
        ],
    }))["summary"]
    assert summary["compared_hours"] == 20
    assert summary["setting_changes"] == [
        {"hour": changed.isoformat(), "entity_id": "input_number.current", "state": "11"}
    ]


def test_what_a_replay_refuses_is_the_actions_error(home_assistant):
    reply = home_assistant.run_action({"entity_id": "sensor.unheard_of"})
    assert "sensor.unheard_of" in reply["error"]["message"]


def test_only_an_administrator_can_run_it(home_assistant):
    assert not home_assistant.run_action(POWER, home_assistant.user_token)["success"]


@pytest.fixture
def long_replay(home_assistant):
    """Its replies, empty until it ends."""
    replies = []
    running = threading.Thread(target=lambda: replies.append(
        home_assistant.run_action({"entity_id": "sensor.counter", "start": "2016-01-01T00:00:00+00:00"})
    ))
    running.start()
    message = ""
    deadline = time.monotonic() + 30
    while "hours done" not in message and time.monotonic() < deadline:
        time.sleep(0.5)
        message = home_assistant.run_action(POWER).get("error", {}).get("message", "")
    assert "A replay of sensor.counter is running" in message and "hours done" in message
    yield replies
    running.join(10)
    assert not running.is_alive()


def config_entry(home_assistant):
    [entry] = home_assistant.hass.config_entries.async_entries("history_rewriter")
    return entry


def wait_for(replies: list) -> dict:
    deadline = time.monotonic() + 10
    while not replies and time.monotonic() < deadline:
        time.sleep(0.1)
    [reply] = replies
    return reply


def test_unloading_stops_the_replay_that_kept_others_out(home_assistant, long_replay):
    entry_id = config_entry(home_assistant).entry_id
    home_assistant.run(home_assistant.hass.config_entries.async_unload(entry_id))
    assert "stopped" in wait_for(long_replay)["error"]["message"]
    assert "set up" in home_assistant.run_action(POWER)["error"]["message"]

    home_assistant.run(home_assistant.hass.config_entries.async_setup(entry_id))
    assert response(home_assistant.run_action(POWER))


def test_a_replay_process_that_dies_is_an_error_and_lets_the_next_run(home_assistant, long_replay):
    config_entry(home_assistant).runtime_data._process.kill()
    assert "log has the details" in wait_for(long_replay)["error"]["message"]
    assert response(home_assistant.run_action(POWER))


def test_the_integration_has_the_packages_version():
    project = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())["project"]
    assert json.loads((INTEGRATION / "manifest.json").read_text())["version"] == project["version"]


@pytest.mark.parametrize("component", ["recorder", "frontend"])
def test_the_pinned_packages_are_those_home_assistant_installs(component):
    manifest = json.loads((Path(homeassistant.__file__).parent / "components" / component / "manifest.json").read_text())
    installed = [f"{name}=={version(name)}" for name in (pin.split("==")[0] for pin in manifest["requirements"])]
    assert installed == manifest["requirements"]
