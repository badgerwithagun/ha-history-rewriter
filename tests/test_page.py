"""The sidebar page's commands, and the page itself in a browser, on a real Home Assistant."""

import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from playwright.sync_api import expect, sync_playwright

from ha_history_rewriter.rewrite import last_settled_hour
from real_home_assistant import RealHomeAssistant

TEMPLATES = """
template:
  - sensor:
      - name: Heat output
        unique_id: heat_output
        unit_of_measurement: W
        state_class: measurement
        state: |
          {% set rise = states('sensor.flow_temperature') | float - 20 %}
          {{ rise * 14 }}
      - name: Heat supplied
        unique_id: heat_supplied
        unit_of_measurement: kWh
        state_class: total_increasing
        state: "{{ states('sensor.heat_meter') | float }}"
      - name: Warm flow
        unique_id: warm_flow
        state_class: measurement
        state: "{{ states('sensor.flow_temperature') | float }}"
        availability: "{{ states('sensor.flow_temperature') | float >= 48 }}"
      - name: Orphan
        unique_id: orphan
        state_class: measurement
        state: "{{ states('sensor.flow_temperature') | float * states('input_number.removed') | float(1) }}"
"""
TIME_ZONE = "Asia/Tokyo"
"""Away from UTC all year, so that a time read in the wrong zone shows."""
HISTORY_END = last_settled_hour(datetime.now(timezone.utc))
HOURS = [HISTORY_END - timedelta(hours=age) for age in range(48, 0, -1)]
CHANGED = 30
"""How many of the hours were recorded with the definition before this one."""
HEAT, ORPHAN = "sensor.heat_output", "sensor.orphan"
RECORDED = [(30.0 + i - 20) * (10 if i < CHANGED else 14) for i in range(len(HOURS))]
RECALCULATED = [(30.0 + i - 20) * 14 for i in range(len(HOURS))]
SUPPLIED, DAILY, COST = "sensor.heat_supplied", "sensor.heat_supplied_daily", "sensor.heat_supplied_cost"
DIAL, TURNED = "sensor.dial", "sensor.dial_turned"
TURNS = [float(i) for i in range(len(HOURS))]
DOUBLE = "0,0\n40,80"
"""Its last old value leaves out the dial's last 7 hours."""


@pytest.fixture(scope="module")
def home_assistant(tmp_path_factory):
    config_dir = tmp_path_factory.mktemp("config")
    (config_dir / "configuration.yaml").write_text(TEMPLATES)
    (config_dir / ".storage").mkdir()
    # Else Home Assistant opens its first-time setup in place of the page
    (config_dir / ".storage" / "onboarding").write_text(json.dumps({
        "version": 4, "minor_version": 1, "key": "onboarding",
        "data": {"done": ["user", "core_config", "analytics", "integration"]},
    }))
    with RealHomeAssistant(config_dir, time_zone=TIME_ZONE) as home_assistant:
        home_assistant.add_statistic("sensor.flow_temperature", "°C", {hour: 30.0 + i for i, hour in enumerate(HOURS)})
        home_assistant.add_statistic(HEAT, "W", dict(zip(HOURS, RECORDED)))
        home_assistant.add_statistic(ORPHAN, "W", {hour: 1.0 for hour in HOURS})
        meter = [float(i) for i in range(len(HOURS))]
        home_assistant.add_total("sensor.heat_meter", "kWh", dict(zip(HOURS, meter)))
        home_assistant.add_total("sensor.heat_supplied", "kWh", dict.fromkeys(HOURS, 0.0), states=meter)
        home_assistant.add_statistic("sensor.warm_flow", "°C", {hour: 30.0 + i for i, hour in enumerate(HOURS)})
        for statistic_id, unit in ((DAILY, "kWh"), (COST, "GBP")):
            home_assistant.add_total(statistic_id, unit, dict.fromkeys(HOURS, 0.0))
        home_assistant.add_statistic(DIAL, "°", dict(zip(HOURS, TURNS)))
        home_assistant.add_total(TURNED, "°", dict(zip(HOURS, TURNS)))
        home_assistant.run(set_up_template_sensors(home_assistant.hass))
        path = "/api/config/config_entries/flow"
        _, form = home_assistant.request(path, {"handler": "history_rewriter"}, home_assistant.admin_token)
        home_assistant.request(f"{path}/{json.loads(form)['flow_id']}", {}, home_assistant.admin_token)
        yield home_assistant


async def set_up_template_sensors(hass):
    from homeassistant.helpers import entity_registry
    from homeassistant.setup import async_setup_component

    hass.states.async_set("sensor.flow_temperature", "50")
    hass.states.async_set("sensor.heat_meter", "48")
    for statistic_id, name in (
        (DAILY, "Heat supplied daily"), (COST, "Heat supplied cost"), (DIAL, "Dial"), (TURNED, "Dial turned")
    ):
        hass.states.async_set(statistic_id, "unknown", {"friendly_name": name})
    assert await async_setup_component(hass, "template", yaml.safe_load(TEMPLATES))
    await hass.async_block_till_done()
    registry = entity_registry.async_get(hass)
    await registry._store.async_save(registry._data_to_save())


def command(home_assistant, name, token=None, **fields):
    return home_assistant.command({"type": f"history_rewriter/{name}"} | fields, token)


def run_to_its_end(home_assistant, name, **fields) -> list[dict]:
    """Every state of the run that the command starts."""
    with home_assistant.websocket() as connection:
        connection.send(json.dumps({"id": 1, "type": "history_rewriter/subscribe"}))
        assert json.loads(connection.recv())["success"]
        connection.recv()
        connection.send(json.dumps({"id": 2, "type": f"history_rewriter/{name}"} | fields))
        states = []
        while not states or states[-1]["status"] == "running":
            message = json.loads(connection.recv(timeout=60))
            if message["type"] == "event":
                states.append(message["event"])
            else:
                assert message["success"], message
        return states


@contextmanager
def configuration(home_assistant, text):
    path = Path(home_assistant.hass.config.config_dir, "configuration.yaml")
    path.write_text(text)
    try:
        yield
    finally:
        path.write_text(TEMPLATES)


def wait_until_idle(home_assistant):
    with home_assistant.websocket() as connection:
        connection.send(json.dumps({"id": 1, "type": "history_rewriter/subscribe"}))
        connection.recv()
        while json.loads(connection.recv(timeout=60))["event"]["status"] == "running":
            pass


def hourly_sums(home_assistant, statistic_id) -> list[float]:
    return hourly(home_assistant, statistic_id, "sum")


def hourly_means(home_assistant, statistic_id=HEAT) -> list[float]:
    return hourly(home_assistant, statistic_id, "mean")


def hourly(home_assistant, statistic_id, kind) -> list[float]:
    reply = home_assistant.command({
        "type": "recorder/statistics_during_period", "statistic_ids": [statistic_id], "period": "hour",
        "start_time": HOURS[0].isoformat(), "end_time": HISTORY_END.isoformat(), "types": [kind],
    })
    return [row[kind] for row in reply["result"][statistic_id]]


def test_a_preview_is_written_then_undone(home_assistant):
    *running, preview = run_to_its_end(home_assistant, "preview", entity_id=HEAT)
    assert {state["status"] for state in running} == {"running"}
    assert preview["result"]["unit"] == "W"
    assert preview["result"]["charts"]["mean"] == [
        [hour.timestamp(), pytest.approx(old), pytest.approx(new)]
        for hour, old, new in zip(HOURS, RECORDED, RECALCULATED)
    ]
    assert hourly_means(home_assistant) == pytest.approx(RECORDED)

    written = run_to_its_end(home_assistant, "write", preview=preview["id"])[-1]
    assert hourly_means(home_assistant) == pytest.approx(RECALCULATED)

    run_to_its_end(home_assistant, "undo", backup=written["result"]["backup"])
    assert hourly_means(home_assistant) == pytest.approx(RECORDED)


def test_only_the_latest_preview_can_be_written(home_assistant):
    earlier = run_to_its_end(home_assistant, "preview", entity_id=HEAT)[-1]
    run_to_its_end(home_assistant, "preview", entity_id=HEAT, end=HOURS[2].isoformat())
    reply = command(home_assistant, "write", preview=earlier["id"])
    assert "no longer the latest" in reply["error"]["message"]


def test_a_definition_changed_since_the_preview_isnt_written(home_assistant):
    preview = run_to_its_end(home_assistant, "preview", entity_id=HEAT)[-1]
    with configuration(home_assistant, TEMPLATES.replace("rise * 14", "rise * 15")):
        reply = command(home_assistant, "write", preview=preview["id"])
    assert "has changed since the preview" in reply["error"]["message"]
    assert hourly_means(home_assistant) == pytest.approx(RECORDED)


def test_a_run_is_refused_while_another_is_going(home_assistant):
    entry = home_assistant.hass.config_entries.async_loaded_entries("history_rewriter")[0]
    with entry.runtime_data.only_run("A rewrite of sensor.other"):
        reply = command(home_assistant, "preview", entity_id=HEAT)
    assert "A rewrite of sensor.other is running" in reply["error"]["message"]


def test_one_of_two_runs_started_together_is_refused(home_assistant):
    with home_assistant.websocket() as one, home_assistant.websocket() as other:
        for connection in (one, other):
            connection.send(json.dumps({"id": 1, "type": "history_rewriter/preview", "entity_id": HEAT}))
        replies = [json.loads(connection.recv()) for connection in (one, other)]
    assert sorted(reply["success"] for reply in replies) == [False, True]
    wait_until_idle(home_assistant)


def test_a_definition_with_a_fixed_state_can_be_previewed(home_assistant):
    template = yaml.safe_dump([{"sensor": [{"name": "Heat output", "state": "5"}]}])
    preview = run_to_its_end(home_assistant, "preview", entity_id=HEAT, template=template)[-1]
    assert {new for _, _, new in preview["result"]["charts"]["mean"]} == {5}


@pytest.mark.parametrize("name", ["definition", "preview"])
def test_a_syntax_error_in_the_configuration_is_shown(home_assistant, name):
    with configuration(home_assistant, "template: [\n"):
        reply = command(home_assistant, name, entity_id=HEAT)
    assert "configuration.yaml" in reply["error"]["message"]


def test_an_emptied_definition_is_refused(home_assistant):
    reply = command(home_assistant, "preview", entity_id=HEAT, template="\n")
    assert reply["error"]["message"] == "The definition to try is empty"


def test_the_definition_is_given_as_it_can_be_edited(home_assistant):
    definition = command(home_assistant, "definition", entity_id=HEAT)["result"]
    orphan = command(home_assistant, "definition", entity_id=ORPHAN)["result"]
    assert "state: \"{{ states('sensor.flow_temperature') | float" in orphan
    assert "state: |\n      {% set rise = states('sensor.flow_temperature') | float - 20 %}\n" in definition
    unknown = command(home_assistant, "definition", entity_id="sensor.none")
    assert "is sensor.none" in unknown["error"]["message"]


def test_inputs_without_a_value_are_named(home_assistant):
    failed = run_to_its_end(home_assistant, "preview", entity_id=ORPHAN)[-1]
    assert (failed["status"], failed["missing_inputs"]) == ("failed", ["input_number.removed"])

    held = run_to_its_end(home_assistant, "preview", entity_id=ORPHAN, settings={"input_number.removed": "2"})[-1]
    assert held["result"]["charts"]["mean"][0][2] == pytest.approx(60)


def test_utility_meters_and_energy_costs_follow_the_sensor(home_assistant):
    preview = run_to_its_end(
        home_assistant, "preview", entity_id=SUPPLIED, utility_meters={DAILY: "daily"}, energy_costs={COST: 0.5}
    )[-1]
    assert [counts["statistic_id"] for counts in preview["result"]["statistics"]] == [SUPPLIED, DAILY, COST]

    written = run_to_its_end(home_assistant, "write", preview=preview["id"])[-1]
    assert hourly_sums(home_assistant, DAILY)[-1] == pytest.approx(47)
    assert hourly_sums(home_assistant, COST)[-1] == pytest.approx(23.5)

    run_to_its_end(home_assistant, "undo", backup=written["result"]["backup"])
    assert hourly_sums(home_assistant, COST) == [0.0] * len(HOURS)


def test_a_remap_is_written_then_undone(home_assistant):
    preview = run_to_its_end(home_assistant, "preview_remap", statistic_id=DIAL, table=DOUBLE, sums=[TURNED])[-1]
    dial, turned = preview["result"]["statistics"]
    assert (dial["hours"], turned["hours"]) == (48, 48)
    # Each hour's mean, min and max
    assert dial["values_outside_table"] == 7 * 3
    assert hourly_means(home_assistant, DIAL) == TURNS

    written = run_to_its_end(home_assistant, "write", preview=preview["id"])[-1]
    assert hourly_means(home_assistant, DIAL) == pytest.approx([min(2 * turn, 80) for turn in TURNS])
    assert hourly_sums(home_assistant, TURNED)[10] == pytest.approx(20)

    run_to_its_end(home_assistant, "undo", backup=written["result"]["backup"])
    assert hourly_means(home_assistant, DIAL) == TURNS
    assert hourly_sums(home_assistant, TURNED) == TURNS


def test_a_table_that_cant_be_used_is_refused(home_assistant):
    failed = run_to_its_end(home_assistant, "preview_remap", statistic_id=DIAL, table="5,1\n5,2")[-1]
    assert (failed["status"], "must increase" in failed["error"]) == ("failed", True)


def test_backups_are_listed_by_the_run_that_made_them(home_assistant):
    preview = run_to_its_end(home_assistant, "preview_remap", statistic_id=DIAL, table=DOUBLE)[-1]
    name = run_to_its_end(home_assistant, "write", preview=preview["id"])[-1]["result"]["backup"]

    def newest(count=2):
        return command(home_assistant, "backups", count=count)["result"]["backups"]

    assert [(file["name"], file["made_by"], file["undone"]) for file in newest(1)] == [(name, "remap", False)]
    run_to_its_end(home_assistant, "undo", backup=name)
    exported = run_to_its_end(home_assistant, "export", statistic_id=DIAL, start=HOURS[2].isoformat())[-1]["result"]

    export, remap = newest()
    assert (remap["name"], remap["made_by"], remap["undone"]) == (name, "remap", True)
    assert (export["name"], export["made_by"]) == (exported["backup"], None)
    [counts] = export["statistics"]
    assert (counts["statistic_id"], counts["hours"]) == (DIAL, 46)


def test_a_file_that_isnt_a_backup_is_listed_with_the_reason(home_assistant):
    folder = Path(command(home_assistant, "backups", count=1)["result"]["folder"])
    folder.mkdir(exist_ok=True)
    stray = folder / "stray.json"
    stray.write_text("[1]")
    try:
        [file] = command(home_assistant, "backups", count=1)["result"]["backups"]
    finally:
        stray.unlink()
    assert (file["name"], file["statistics"], "isn't a backup" in file["error"]) == ("stray.json", [], True)


@pytest.mark.parametrize("name, fields", [
    ("subscribe", {}), ("definition", {"entity_id": HEAT}), ("preview", {"entity_id": HEAT}), ("write", {"preview": "1"}),
    ("preview_remap", {"statistic_id": DIAL, "table": DOUBLE}), ("export", {"statistic_id": DIAL}),
    ("undo", {"backup": "backup.jsonl"}), ("restore", {"backup": "backup.jsonl"}), ("backups", {"count": 1}),
])
def test_only_administrators_can_use_the_page(home_assistant, name, fields):
    reply = command(home_assistant, name, home_assistant.user_token, **fields)
    assert reply["error"]["code"] == "unauthorized"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        installed = {"executable_path": path} if (path := os.environ.get("CHROMIUM")) else {"channel": "chrome"}
        with playwright.chromium.launch(args=["--no-proxy-server"], **installed) as browser:
            yield browser


@pytest.fixture
def page(home_assistant, browser):
    context = browser.new_context(locale="en-GB", timezone_id=TIME_ZONE, viewport={"width": 1280, "height": 1000})
    tokens = {
        "access_token": home_assistant.admin_token, "token_type": "Bearer", "expires_in": 1800, "refresh_token": "none",
        "hassUrl": home_assistant.url, "clientId": f"{home_assistant.url}/",
        "expires": (datetime.now().timestamp() + 1700) * 1000,
    }
    context.add_init_script(f"localStorage.setItem('hassTokens', JSON.stringify({json.dumps(tokens)}))")
    page = context.new_page()
    page.set_default_timeout(10_000)
    # Home Assistant asks whether to keep the port the test chose
    page.add_locator_handler(
        page.get_by_role("button", name="Confirm", exact=True), lambda confirm: confirm.click(), times=1
    )
    page.goto(f"{home_assistant.url}/history-rewriter")
    yield page.locator("history-rewriter-page")
    context.close()


def choose_sensor(page, name):
    # The page opens at the tab of the last run
    page.get_by_role("tab", name="Recalculate").click()
    choose_option(page, page.locator("ha-entity-picker").first, name)


def preview(page, name):
    """Waits for the result, as the page shows the run before until this one starts."""
    page.locator("#preview").click()
    expect(page.get_by_text(f"Preview of {name}: nothing written yet")).to_be_visible(timeout=10_000)


def test_a_changed_sensors_history_is_fixed_and_undone_on_the_page(home_assistant, page):
    choose_sensor(page, "Heat output")
    expect(page.locator("#definition")).to_contain_text("{{ rise * 14 }}")
    page.locator("#preview").click()
    expect(page.locator(".difference")).to_have_text("30 of 48 hours differ, by up to 156 W.")
    expect(page.locator("ha-chart-base canvas").first).to_be_visible()

    page.locator("#write").click()
    expect(page.get_by_text("Write to history: replace 48 hours?")).to_be_visible()
    page.locator("#confirm").click()
    expect(page.get_by_text("The history of Heat output is written.")).to_be_visible()
    assert hourly_means(home_assistant) == pytest.approx(RECALCULATED)

    page.page.reload()
    page.locator("#undo").click()
    expect(page.get_by_text("Undone: the history is back as it was.")).to_be_visible()
    assert hourly_means(home_assistant) == pytest.approx(RECORDED)


def test_a_total_whose_running_total_alone_is_wrong_shows_a_difference(page):
    choose_sensor(page, "Heat supplied")
    preview(page, "Heat supplied")
    expect(page.locator(".difference")).to_have_text([
        "No difference in 48 hours.", "47 of 48 hours differ, by up to 47 kWh.",
    ])


BLUE, ORANGE = "rgb(0, 154, 199)", "rgb(255, 152, 0)"


@pytest.mark.parametrize("theme, recorded, recalculated", [
    ({}, BLUE, ORANGE),
    ({"--primary-color": "#03a9f4", "--accent-color": "#00c853"}, "rgb(3, 169, 244)", "rgb(0, 200, 83)"),
    ({"--primary-color": "#03a9f4", "--accent-color": "#03a9f4"}, "rgb(3, 169, 244)", ORANGE),
    ({"--primary-color": "#ff9800", "--accent-color": "#ffa000"}, ORANGE, BLUE),
    ({"--primary-color": "light-dark(#123456, #123456)", "--accent-color": "light-dark(#fedcba, #fedcba)"},
     "rgb(18, 52, 86)", "rgb(254, 220, 186)"),
], ids=["default theme", "own accent", "accent same as primary", "accent like primary", "light-dark()"])
def test_the_lines_of_a_chart_can_be_told_apart(page, theme, recorded, recalculated):
    page.page.evaluate("""(theme) => Object.entries(theme).forEach(([name, colour]) => {
        document.documentElement.style.setProperty(name, colour);
    })""", theme)
    choose_sensor(page, "Heat output")
    preview(page, "Heat output")
    lines = page.locator("ha-chart-base").evaluate(
        "(chart) => chart.data.map(({ name, color, lineStyle }) => [name, color, lineStyle.opacity])"
    )
    assert lines == [["Recorded", recorded, 0.5], ["Recalculated", recalculated, 0.5]]


def test_hours_that_would_be_cleared_count_as_differences(page):
    choose_sensor(page, "Warm flow")
    preview(page, "Warm flow")
    expect(page.locator(".difference")).to_have_text(
        "18 of 48 hours differ. Recorded but not recalculated: 18 hours."
    )


def test_the_page_asks_for_a_missing_inputs_value(page):
    choose_sensor(page, "Orphan")
    page.locator("#preview").click()
    expect(page.get_by_text("which Home Assistant has no value for")).to_be_visible()
    page.locator("ha-selector-text input").fill("2")
    preview(page, "Orphan")
    expect(page.locator(".difference")).to_contain_text("48 of 48 hours differ")

    choose_sensor(page, "Heat output")
    expect(page.locator("#definition")).to_contain_text("{{ rise * 14 }}")
    expect(page.locator("ha-selector-text")).to_have_count(0)


def test_a_preview_of_other_fields_cant_be_written(page):
    choose_sensor(page, "Heat output")
    preview(page, "Heat output")
    expect(page.locator("#write")).to_be_visible()
    page.get_by_text("Try a different one").click()
    expect(page.locator("ha-code-editor")).to_be_visible()
    expect(page.locator("#write")).to_have_count(0)
    expect(page.get_by_text("Preview again to write.")).to_be_visible()


def test_changing_which_definition_is_used_is_next_to_it(page):
    def assert_in_order(*shown):
        tops = [each.bounding_box()["y"] for each in shown]
        assert tops == sorted(tops)

    totals = page.get_by_role("heading", name="Totals that follow this sensor")
    choose_sensor(page, "Heat supplied")
    try_another = page.get_by_text("Try a different one")
    expect(try_another).to_be_visible()
    assert_in_order(page.locator("#definition"), try_another, totals, page.locator("#preview"))

    try_another.click()
    use_saved = page.get_by_text("Use the saved one")
    expect(use_saved).to_be_visible()
    expect(page.locator("ha-code-editor")).to_be_visible()
    values = page.get_by_role("heading", name="Values to hold for the whole period")
    unchanged = page.get_by_text("This doesn't change the sensor's own definition.")
    assert_in_order(page.locator("ha-code-editor"), unchanged, use_saved, values, totals, page.locator("#preview"))

    use_saved.click()
    expect(page.locator("#definition")).to_be_visible()
    expect(values).to_have_count(0)


def test_part_of_the_history_can_be_written(page):
    choose_sensor(page, "Heat output")
    page.get_by_text("Part of it").click()
    start = HOURS[-1].astimezone(ZoneInfo(TIME_ZONE))
    choose_date(page, start)
    hour_field = page.locator("ha-time-input input").first
    hour_field.press("Control+a")
    hour_field.press_sequentially(str(start.hour))
    hour_field.press("Tab")
    expect(hour_field).to_have_value(str(start.hour))
    page.locator("#preview").click()
    expect(page.locator(".difference")).to_have_text("No difference in 1 hour.")
    expect(page.locator("#write")).to_be_visible()


def choose_date(page, date):
    """In the first date field, whose calendar opens on this month."""
    page.locator("ha-date-input").first.click()
    calendar = page.page.locator("ha-dialog-date-picker")
    if date.month != datetime.now(date.tzinfo).month:
        calendar.locator("[slot=previous]").click()
    calendar.locator("calendar-month").get_by_text(str(date.day), exact=True).click()
    calendar.get_by_text("OK", exact=True).click()
    # It takes the focus back until it has closed
    expect(calendar.locator("calendar-month")).to_be_hidden()


def choose_statistic(page, name, picker=0):
    choose_option(page, page.locator("ha-statistic-picker").nth(picker), name)


def choose_option(page, picker, name):
    picker.click()
    # A choice made before it has finished opening is lost
    expect(picker.locator("ha-picker-field.opened")).to_be_visible()
    options = page.page.locator("ha-picker-combo-box")
    options.get_by_text(name, exact=True).last.click()
    # It takes the focus back until it has closed
    expect(options).to_have_count(0)


def fill_table(page, *values):
    for field, value in zip(page.locator("#table input").all(), values, strict=True):
        field.fill(str(value))


def test_totals_that_follow_a_sensor_are_added_on_the_page(home_assistant, page):
    choose_sensor(page, "Heat supplied")
    page.get_by_text("All history, up to now").click()
    page.get_by_text("Add a utility meter").click()
    choose_statistic(page, "Heat supplied daily")
    page.get_by_text("Add an energy cost").click()
    choose_statistic(page, "Heat supplied cost", picker=1)

    # Neither the reset nor the kind of price can be cleared
    expect(page.locator("ha-selector-select").get_by_role("button", name="Clear")).to_have_count(0)

    page.locator("#preview").click()
    expect(page.get_by_text("Give a price for Heat supplied cost.")).to_be_visible()

    page.locator("ha-selector-number input").fill("0.5")
    preview(page, "Heat supplied")
    expect(page.locator("td:first-child")).to_have_text(["Heat supplied", "Heat supplied daily", "Heat supplied cost"])
    expect(page.locator("td:last-child")).to_have_text(["shifted by 47", "shifted by 47", "shifted by 23.5"])


def test_a_sensor_is_remapped_and_undone_on_the_page(home_assistant, page):
    page.get_by_role("tab", name="Remap").click()
    choose_statistic(page, "Dial")
    page.locator("#preview").click()
    expect(page.get_by_text("The table needs at least two rows")).to_be_visible()

    fill_table(page, 40, 80, 0, 0)
    preview(page, "Dial")
    expect(page.get_by_text("21 values outside the table would be set to the new value of the table's nearest row.")).to_be_visible()
    page.locator("#write").click()
    expect(page.get_by_text("Write to history: convert 48 hours?")).to_be_visible()
    page.locator("#confirm").click()
    expect(page.get_by_text("The history of Dial is written.")).to_be_visible()
    assert hourly_means(home_assistant, DIAL)[10] == pytest.approx(20)

    page.page.reload()
    expect(page.get_by_role("tab", name="Remap")).to_have_attribute("aria-selected", "true")
    page.locator("#undo").click()
    expect(page.get_by_text("Undone: the history is back as it was.")).to_be_visible()
    assert hourly_means(home_assistant, DIAL) == TURNS


def paste_table(page, copied):
    page.get_by_role("tab", name="Remap").click()
    page.locator("#table input").first.evaluate("""(field, text) => {
        const clipboardData = new DataTransfer();
        clipboardData.setData("text", text);
        field.dispatchEvent(new ClipboardEvent("paste", { clipboardData, bubbles: true, composed: true, cancelable: true }));
    }""", copied)


@pytest.mark.parametrize("copied, values", [
    ("Old\tNew\n0\t0,5\n20\t30\n", ["0", "0.5", "20", "30"]),
    ("old,new\n0,0.5\n20,30", ["0", "0.5", "20", "30"]),
    ("-1,000\t2,500\n1,234.5\t1,234,567", ["-1000", "2500", "1234.5", "1234567"]),
    ("0,125\t1.234,5\n1 000,5\t1.234.567", ["0.125", "1234.5", "1000.5", "1234567"]),
])
def test_a_table_can_be_pasted(page, copied, values):
    paste_table(page, copied)
    expect(page.locator("#table input").last).to_have_value(values[-1])
    assert [field.input_value() for field in page.locator("#table input").all()] == values
    expect(page.get_by_text("Left out of what you pasted")).to_have_count(0)


def test_pasted_lines_without_two_numbers_are_named(page):
    paste_table(page, "Old\tNew\n0\t0\n5\tunknown\n1,23.4\t6\n40\t80\n")
    expect(page.get_by_text("Left out of what you pasted")).to_contain_text("5 unknown; 1,23.4 6")
    expect(page.locator("#table input")).to_have_count(4)

    page.locator("ha-alert").get_by_role("button").click()
    expect(page.get_by_text("Left out of what you pasted")).to_have_count(0)


def test_a_preview_followed_by_a_run_in_another_tab_cant_be_written(page):
    choose_sensor(page, "Heat output")
    preview(page, "Heat output")
    page.get_by_role("tab", name="Remap").click()
    choose_statistic(page, "Dial")
    fill_table(page, 0, 0, 40, 80)
    preview(page, "Dial")

    page.get_by_role("tab", name="Recalculate").click()
    expect(page.get_by_text("Another run has been made since this preview.")).to_be_visible()
    expect(page.locator("#write")).to_have_count(0)


def test_a_sensor_is_exported_and_restored_on_the_page(home_assistant, page):
    page.get_by_role("tab", name="Backups").click()
    choose_statistic(page, "Dial")
    page.locator("#export").click()
    expect(page.get_by_text("Exported as sensor.dial_")).to_be_visible()
    newest = page.locator("table").last.locator("tr").nth(1)
    expect(newest).to_contain_text("Dial")
    expect(newest).to_contain_text("Export or restore")

    preview_run = run_to_its_end(home_assistant, "preview_remap", statistic_id=DIAL, table=DOUBLE)[-1]
    run_to_its_end(home_assistant, "write", preview=preview_run["id"])
    expect(newest).to_contain_text("Remap")
    page.locator("table").last.locator("tr").nth(2).get_by_text("Restore").last.click()
    expect(page.get_by_text("Restore Dial?")).to_be_visible()
    page.locator("#confirm").click()
    expect(page.get_by_text("What was there before is saved as")).to_be_visible()
    assert hourly_means(home_assistant, DIAL) == TURNS


def wait_for_backups_that_fit(page, in_one_line):
    """Waits, as a resize takes a moment to hide the sidebar, and a newer list replaces the one shown."""
    page.page.wait_for_function("""([page, inOneLine]) => {
        const table = page.shadowRoot.querySelector(".backups table");
        const exported = [...table?.rows ?? []].find((row) => row.textContent.includes("Dial"));
        if (!exported) return false;
        const [name, period, made] = [...exported.cells].map((cell) => cell.getBoundingClientRect().y);
        return (inOneLine ? name === period && period === made : name < period && period < made)
            && table.scrollWidth <= table.parentElement.clientWidth;
    }""", arg=[page.element_handle(), in_one_line])


def test_backups_are_a_table_where_it_fits_and_flow_where_it_does_not(home_assistant, page, request):
    stray = Path(command(home_assistant, "backups", count=1)["result"]["folder"]) / f"sensor.{'long_name_' * 12}.json"
    stray.parent.mkdir(exist_ok=True)
    stray.write_text("[1]")
    request.addfinalizer(stray.unlink)
    run_to_its_end(home_assistant, "export", statistic_id=DIAL)
    page.get_by_role("tab", name="Backups").click()
    heading = page.locator(".backups th").first
    expect(page.locator(".backups tr").filter(has_text="Dial")).not_to_have_count(0)
    original = page.page.viewport_size
    try:
        page.page.set_viewport_size({"width": 1920, "height": 900})
        expect(heading).to_be_visible()
        wait_for_backups_that_fit(page, in_one_line=True)
        for width in (1366, 390):
            page.page.set_viewport_size({"width": width, "height": 900})
            expect(heading).to_be_hidden()
            wait_for_backups_that_fit(page, in_one_line=False)
    finally:
        page.page.set_viewport_size(original)


def test_a_run_is_undone_from_the_backups(home_assistant, page):
    preview_run = run_to_its_end(home_assistant, "preview", entity_id=HEAT)[-1]
    run_to_its_end(home_assistant, "write", preview=preview_run["id"])
    page.get_by_role("tab", name="Backups").click()
    newest = page.locator("table").last.locator("tr").nth(1)
    expect(newest).to_contain_text("Rewrite")
    newest.get_by_text("Undo", exact=True).click()
    expect(page.get_by_text("Undo the rewrite of Heat output?")).to_be_visible()
    page.locator("#confirm").click()
    expect(newest).to_contain_text("Rewrite, undone")
    assert hourly_means(home_assistant) == pytest.approx(RECORDED)


def test_a_day_can_be_chosen_where_hours_start_at_half_past(home_assistant, page):
    def set_time_zone(name):
        home_assistant.run(home_assistant.hass.config.async_update(time_zone=name))

    set_time_zone("Asia/Kolkata")
    try:
        page.page.reload()
        choose_sensor(page, "Heat output")
        page.get_by_text("Part of it").click()
        expect(page.get_by_text("At 30 minutes past").first).to_be_visible()
        choose_date(page, HOURS[-1].astimezone(ZoneInfo("Asia/Kolkata")))
        preview(page, "Heat output")
        expect(page.locator("#write")).to_be_visible()
    finally:
        set_time_zone(TIME_ZONE)


@pytest.mark.parametrize("date, time_zone, first_time", [
    ("2026-11-27", "Europe/Lisbon", "00:00:00"),
    ("2026-11-27", "Asia/Kolkata", "00:30:00"),
    ("2026-11-27", "Asia/Kathmandu", "00:45:00"),
    ("2026-01-15", "Australia/Lord_Howe", "00:00:00"),
    ("2026-06-15", "Australia/Lord_Howe", "00:30:00"),
    # The clock goes back half an hour at 02:00
    ("2026-04-05", "Australia/Lord_Howe", "00:00:00"),
])
def test_a_day_starts_at_its_own_first_hour(page, date, time_zone, first_time):
    expect(page.get_by_text("Recalculate", exact=True).first).to_be_visible()
    assert page.page.evaluate(
        """async ([date, timeZone]) => {
            const { panels } = document.querySelector("home-assistant").hass;
            const { module_url } = panels["history-rewriter"].config._panel_custom;
            return (await import(module_url)).firstTimeOf(date, timeZone);
        }""",
        [date, time_zone],
    ) == first_time
