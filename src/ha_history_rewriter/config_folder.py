"""Finds a template sensor's definition in Home Assistant's config folder: its YAML, or a template helper's options.

Home Assistant has no API that returns a template entity's configuration, so the folder is read directly. It is
only read. Secrets are never read: a !secret, like any other tag it doesn't follow, becomes text such as "!secret <name>".
"""

import json
from pathlib import Path

import yaml

from .backtest_errors import TemplateFileError
from .template_sensor import _entity_id

HELPER_FIELDS = ("name", "state", "unit_of_measurement", "device_class", "state_class")


def find_template(config_dir: Path, entity_id: str) -> str:
    """The YAML, as under template: in configuration.yaml, of the template sensor that is entity_id."""
    registry_entry = next(
        (entry for entry in _storage(config_dir, "core.entity_registry")["entities"] if entry["entity_id"] == entity_id),
        None,
    )
    if registry_entry is not None and registry_entry["platform"] != "template":
        raise TemplateFileError(f"{entity_id} is made by {registry_entry['platform']}, not by a template")
    if registry_entry is not None and registry_entry.get("config_entry_id"):
        section = _helper_section(config_dir, registry_entry["config_entry_id"], entity_id)
    else:
        section = _yaml_section(config_dir, entity_id, registry_entry and registry_entry["unique_id"])
    return yaml.dump([section], Dumper=_Dumper, allow_unicode=True, sort_keys=False, width=float("inf"))


def _helper_section(config_dir: Path, config_entry_id: str, entity_id: str) -> dict:
    """A template helper made in the UI, as the YAML that would make it."""
    [entry] = [entry for entry in _storage(config_dir, "core.config_entries")["entries"]
               if entry["entry_id"] == config_entry_id]
    options = entry["options"]
    if options.get("template_type") != "sensor":
        raise TemplateFileError(f"{entity_id} is a {options.get('template_type')} template helper, not a sensor")
    sensor = {field: options[field] for field in HELPER_FIELDS if options.get(field) is not None}
    if availability := (options.get("additional_options") or {}).get("availability"):
        sensor["availability"] = availability
    return {"sensor": [sensor | {"default_entity_id": entity_id}]}


def _yaml_section(config_dir: Path, entity_id: str, unique_id: str | None) -> dict:
    """The template: section in configuration.yaml or a package that defines the sensor, with only that sensor.

    A sensor with a unique ID is matched by it, as the entity may have been renamed; one without, by its entity ID.
    """
    configuration = _load(Path(config_dir) / "configuration.yaml") or {}
    packages = (configuration.get("homeassistant") or {}).get("packages") or {}
    sections = [
        section
        for holder in [configuration, *packages.values()]
        if isinstance(holder, dict)
        for section in _as_list(holder.get("template") or [])
    ]
    for section in sections:
        for sensor in _as_list(section.get("sensor") or []):
            sensor_unique_id = sensor.get("unique_id")
            if sensor_unique_id and section.get("unique_id"):
                sensor_unique_id = f"{section['unique_id']}-{sensor_unique_id}"
            if (unique_id and sensor_unique_id == unique_id) or (not unique_id and _entity_id(sensor) == entity_id):
                return section | {"sensor": [sensor | {"default_entity_id": entity_id}]}
    raise TemplateFileError(f"No template sensor in {config_dir}'s YAML is {entity_id}")


def _storage(config_dir: Path, name: str) -> dict:
    path = Path(config_dir) / ".storage" / name
    try:
        return json.loads(path.read_text())["data"]
    except FileNotFoundError:
        raise TemplateFileError(f"No {path}: give --config-dir, Home Assistant's config folder") from None


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


class _Dumper(yaml.SafeDumper):
    """Writes templates as people do: several lines as a | block, and one with single quotes in double quotes."""


def _represent_text(dumper: _Dumper, text: str) -> yaml.ScalarNode:
    style = "|" if "\n" in text else '"' if "'" in text and '"' not in text else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", text, style=style)


_Dumper.add_representer(str, _represent_text)


class _Loader(yaml.SafeLoader):
    """Home Assistant's YAML tags: includes are followed, secrets and environment variables are left as text."""


def _load(path: Path):
    with Path(path).open() as file:
        return yaml.load(file, _Loader)


def _relative(loader: _Loader, node) -> Path:
    return Path(loader.name).parent / loader.construct_scalar(node)


def _yaml_files(directory: Path) -> list[Path]:
    """As Home Assistant includes a folder: its YAML files and its subfolders', but not secrets.yaml or hidden ones."""
    return sorted(
        path for path in directory.rglob("*.yaml")
        if path.name != "secrets.yaml" and not any(part.startswith(".") for part in path.relative_to(directory).parts)
    )


def _include_dir_merge_named(loader, node):
    merged = {}
    for path in _yaml_files(_relative(loader, node)):
        merged |= _load(path) or {}
    return merged


_Loader.add_constructor("!include", lambda loader, node: _load(_relative(loader, node)))
_Loader.add_constructor(
    "!include_dir_named", lambda loader, node: {path.stem: _load(path) for path in _yaml_files(_relative(loader, node))}
)
_Loader.add_constructor("!include_dir_list", lambda loader, node: [_load(path) for path in _yaml_files(_relative(loader, node))])
_Loader.add_constructor(
    "!include_dir_merge_list",
    lambda loader, node: [item for path in _yaml_files(_relative(loader, node)) for item in _load(path) or []],
)
_Loader.add_constructor("!include_dir_merge_named", _include_dir_merge_named)
_Loader.add_constructor("!secret", lambda loader, node: f"!secret {loader.construct_scalar(node)}")
_Loader.add_multi_constructor(
    "!", lambda loader, suffix, node: f"!{suffix} {loader.construct_scalar(node)}" if isinstance(node, yaml.ScalarNode) else None
)
