"""Finding a template sensor's definition in Home Assistant's config folder."""

import json
import textwrap

import pytest
import yaml

from ha_history_rewriter.backtest_errors import TemplateFileError
from ha_history_rewriter.config_folder import find_template

CONFIGURATION = """
homeassistant:
  packages: !include_dir_named packages
  auth_providers: !secret auth
template: !include templates.yaml
"""


def write_config(config_dir, packages=(), templates="", registry=(), config_entries=()):
    """A config folder: configuration.yaml with packages and templates.yaml, and the two .storage files read."""
    (config_dir / "packages").mkdir(parents=True)
    (config_dir / ".storage").mkdir()
    (config_dir / "configuration.yaml").write_text(CONFIGURATION)
    (config_dir / "templates.yaml").write_text(textwrap.dedent(templates) or "[]")
    for name, text in dict(packages).items():
        (config_dir / "packages" / name).write_text("template:" + textwrap.dedent(text).replace("\n", "\n  "))
    (config_dir / ".storage" / "core.entity_registry").write_text(json.dumps({"data": {"entities": list(registry)}}))
    (config_dir / ".storage" / "core.config_entries").write_text(json.dumps({"data": {"entries": list(config_entries)}}))


def registered(entity_id, unique_id, platform="template", config_entry_id=None):
    return {"entity_id": entity_id, "unique_id": unique_id, "platform": platform, "config_entry_id": config_entry_id}


SECTION = """
- unique_id: section
  triggers:
    - trigger: state
      entity_id: sensor.distance
  sensor:
    - name: Level
      unique_id: level
      state: "{{ states('sensor.distance') | float * 2 }}"
    - name: Other
      state: "1"
"""


def test_a_package_sensor_is_found_by_its_unique_id_after_a_rename(tmp_path):
    write_config(tmp_path, packages={"package.yaml": SECTION}, registry=[registered("sensor.renamed", "section-level")])
    [section] = yaml.safe_load(find_template(tmp_path, "sensor.renamed"))
    assert section["triggers"] == [{"trigger": "state", "entity_id": "sensor.distance"}]
    assert [(sensor["name"], sensor["default_entity_id"]) for sensor in section["sensor"]] == [
        ("Level", "sensor.renamed")
    ]


def test_a_sensor_without_a_unique_id_is_found_by_its_entity_id(tmp_path):
    write_config(tmp_path, templates=SECTION)
    [section] = yaml.safe_load(find_template(tmp_path, "sensor.other"))
    assert [sensor["name"] for sensor in section["sensor"]] == ["Other"]


def test_a_template_helper_made_in_the_ui_is_found_through_its_config_entry(tmp_path):
    write_config(
        tmp_path,
        registry=[registered("sensor.outside", "01J", config_entry_id="entry")],
        config_entries=[{"entry_id": "entry", "domain": "template", "options": {
            "template_type": "sensor", "name": "Outside", "state": "{{ 1 }}", "unit_of_measurement": "°C",
            "device_class": None, "device_id": "device", "additional_options": {"availability": "{{ true }}"},
        }}],
    )
    assert yaml.safe_load(find_template(tmp_path, "sensor.outside")) == [{"sensor": [{
        "name": "Outside", "state": "{{ 1 }}", "unit_of_measurement": "°C", "availability": "{{ true }}",
        "default_entity_id": "sensor.outside",
    }]}]


@pytest.mark.parametrize("entity_id, registry, message", [
    ("sensor.power", [registered("sensor.power", "x", platform="mqtt")], "made by mqtt"),
    ("sensor.missing", [], "No template sensor"),
])
def test_refuses_a_sensor_it_cant_find_a_template_for(tmp_path, entity_id, registry, message):
    write_config(tmp_path, templates=SECTION, registry=registry)
    with pytest.raises(TemplateFileError, match=message):
        find_template(tmp_path, entity_id)
