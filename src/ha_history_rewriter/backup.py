"""Backups of a statistic's hourly rows, in the shape recorder.import_statistics takes."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from .reader import HistoryReader, UnknownStatisticError
from .recorder import RecorderDatabase, RecorderError, first_whole_hour, open_database, restore_snapshot

if TYPE_CHECKING:
    from .client import HomeAssistantClient

ROW_FIELDS = ("mean", "min", "max", "state", "sum")
CIRCULAR_MEAN = 2


CLEAR_RANGE_VERSION = (2026, 12)
"""The first Home Assistant release checked to clear only a range of a statistic's rows: older ones clear it all."""


class UnsupportedStatisticError(Exception):
    pass


class UnsupportedVersionError(Exception):
    pass


class UnreadableFileError(Exception):
    pass


def require_range_clear(client: HomeAssistantClient, statistic_id: str):
    year, month = (int(part) for part in client.ha_version.split(".")[:2])
    if (year, month) < CLEAR_RANGE_VERSION:
        raise UnsupportedVersionError(
            f"{statistic_id}: replacing a period of statistics needs Home Assistant "
            f"{'.'.join(map(str, CLEAR_RANGE_VERSION))} or later to clear it, but this is {client.ha_version}"
        )


def export_statistic(
    client: HomeAssistantClient,
    statistic_id: str,
    period_start: datetime,
    period_end: datetime,
    recorder: Path | RecorderDatabase | None = None,
) -> dict:
    """The statistic's hourly rows, as a backup.

    With the recorder's database, its 5-minute rows and its entity's recorded states go in the backup's recorder.
    An entity with recorded states and no statistics, such as a binary sensor, gets a backup of its states alone:
    metadata null and no rows.
    """
    exported_at = datetime.now(timezone.utc)
    try:
        ha_metadata, rows = read_statistic(client, statistic_id, period_start, period_end)
    except UnknownStatisticError:
        if recorder is None:
            raise
        return _states_only_backup(client, statistic_id, exported_at, period_start, period_end, recorder)
    backup = {
        "statistic_id": statistic_id,
        "exported_at": exported_at.isoformat(),
        "ha_version": client.ha_version,
        "metadata": {
            "statistic_id": statistic_id,
            "source": ha_metadata["source"],
            "name": ha_metadata["name"],
            "unit_of_measurement": ha_metadata["statistics_unit_of_measurement"],
            "mean_type": ha_metadata["mean_type"],
            "has_sum": ha_metadata["has_sum"],
        },
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "rows": rows,
    }
    if recorder is not None:
        backup["recorder"] = open_database(recorder).snapshot(statistic_id, period_start, period_end).to_json()
    return backup


def _states_only_backup(
    client: HomeAssistantClient,
    entity_id: str,
    exported_at: datetime,
    period_start: datetime,
    period_end: datetime,
    recorder: Path | RecorderDatabase,
) -> dict:
    snapshot = open_database(recorder).snapshot(entity_id, period_start, period_end)
    if not snapshot.states and open_database(recorder).last_state_before(entity_id, period_end) is None:
        raise UnknownStatisticError(f"No statistics or recorded states found for {entity_id}")
    return {
        "statistic_id": entity_id,
        "exported_at": exported_at.isoformat(),
        "ha_version": client.ha_version,
        "metadata": None,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "rows": [],
        "recorder": snapshot.to_json(),
    }


def is_states_only(backup: dict) -> bool:
    """A backup of an entity's recorded states alone: it has no statistics."""
    return backup.get("metadata") is None


@dataclass
class PendingLog:
    """Entries for the log at path, held back until what they record has been committed."""

    path: Path
    entries: list[dict] = field(default_factory=list)


def append_to_log(log_file: Path | PendingLog, *entries: dict):
    if isinstance(log_file, PendingLog):
        log_file.entries.extend(entries)
        return
    _mend_last_line(Path(log_file))
    with Path(log_file).open("a") as file:
        file.write("".join(json.dumps(entry) + "\n" for entry in entries))


def read_log(log_file: Path | PendingLog) -> list[dict]:
    path = log_file.path if isinstance(log_file, PendingLog) else Path(log_file)
    lines = path.read_bytes().splitlines(keepends=True)
    if lines and not _is_whole(lines[-1]):
        lines.pop()
    entries = []
    for number, line in enumerate(lines, 1):
        entry = _json_or_none(line)
        if not isinstance(entry, dict) or "action" not in entry:
            raise UnreadableFileError(f"Line {number} of {path} isn't a log entry: correct or remove it")
        entries.append(entry)
    return entries


def _mend_last_line(log_file: Path):
    """Removes a last line that a crash cut off, which would spoil the next entry too."""
    if not log_file.is_file():
        return
    with log_file.open("rb+") as file:
        content = file.read()
        if not content or content.endswith(b"\n"):
            return
        last_line = content.splitlines()[-1]
        if _is_whole(last_line):
            file.write(b"\n")
        else:
            file.truncate(len(content) - len(last_line))


def _is_whole(last_line: bytes) -> bool:
    return last_line.endswith(b"\n") or _json_or_none(last_line) is not None


def _json_or_none(line: bytes):
    try:
        return json.loads(line)
    except ValueError:
        return None


def write_backup(backup: dict, stream: TextIO):
    """One line of JSON, flushed before anything is written to Home Assistant."""
    stream.write(json.dumps(backup) + "\n")
    stream.flush()


def read_backups(text: str) -> list[dict]:
    """Every backup in text: JSON values one after another, one per line or pretty-printed, as cat joins them."""
    decoder = json.JSONDecoder()
    text, backups, position = text.strip(), [], 0
    while position < len(text):
        backup, position = decoder.raw_decode(text, position)
        backups.append(backup)
        while position < len(text) and text[position].isspace():
            position += 1
    return backups


def backup_id(backup: dict) -> str:
    """Names a backup in the log: the statistic and the time it was exported."""
    return f"{backup['statistic_id']} {backup['exported_at']}"


def legacy_backup_name(backup: dict) -> str:
    """The file name versions before backup_id gave a backup, which their log entries name it by."""
    return f"{backup['statistic_id']}_{datetime.fromisoformat(backup['exported_at']):%Y%m%dT%H%M%S%fZ}.json"


def read_statistic(
    client: HistoryReader, statistic_id: str, period_start: datetime, period_end: datetime
) -> tuple[dict, list[dict]]:
    """The statistic's metadata, and its hourly rows in its statistics unit, shaped for import."""
    ha_metadata = client.get_statistics_metadata(statistic_id)
    unit_class = ha_metadata["unit_class"]
    units_wanted = {unit_class: ha_metadata["statistics_unit_of_measurement"]} if unit_class is not None else None
    rows = client.statistics_during_period(statistic_id, period_start, period_end, units_wanted)
    return ha_metadata, [_row_for_import(row) for row in rows]


def restore(
    client: HomeAssistantClient,
    backup: dict,
    log_file: Path | PendingLog | None = None,
    recorder: Path | RecorderDatabase | None = None,
) -> dict:
    """Replaces the backup's period with its rows, so hours it had no row for end up empty.

    With the recorder's database, the period's 5-minute rows and recorded states are put back from the backup too.
    A backup of recorded states alone (is_states_only) needs the recorder's database, and puts back only those.
    The log entry is appended to log_file, if given, and returned.
    """
    states_only = is_states_only(backup)
    if states_only and recorder is None:
        raise RecorderError(f"{backup_id(backup)} holds only recorded states: restore it with the recorder's database")
    if recorder is not None and "recorder" not in backup:
        raise RecorderError(f"{backup_id(backup)} was exported without the recorder's database")
    if states_only:
        restore_snapshot(recorder, backup["recorder"])
    else:
        replace_period(client, backup)
        if recorder is not None:
            restore_snapshot(recorder, backup["recorder"], cleared_until=datetime.fromisoformat(backup["period_end"]))
    log_entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "action": "restore",
        "statistic_id": backup["statistic_id"],
        "period_start": backup["period_start"],
        "period_end": backup["period_end"],
        "row_count": len(backup["rows"]),
        "backup": backup_id(backup),
    }
    if states_only:
        log_entry["states_only"] = True
    elif backup["metadata"]["name"] is None and client.names_unnamed_statistics:
        log_entry["name_changed"] = {"from": None, "to": backup["statistic_id"]}
    if log_file is not None:
        append_to_log(log_file, log_entry)
    return log_entry


def replace_period(client: HomeAssistantClient, backup: dict):
    """Clears the backup's period, hourly and 5-minute rows, then imports its rows."""
    statistic_id = backup["statistic_id"]
    require_range_clear(client, statistic_id)
    client.require_importable(backup["metadata"])
    start, end = (datetime.fromisoformat(backup[time]) for time in ("period_start", "period_end"))
    client.clear_statistics(statistic_id, first_whole_hour(start), end)
    if backup["rows"]:
        client.import_statistics(backup["metadata"], backup["rows"])


def _row_for_import(row: dict) -> dict:
    return (
        {"start": _from_milliseconds(row["start"])}
        | {name: row.get(name) for name in ROW_FIELDS}
        | {"last_reset": _from_milliseconds(row["last_reset"]) if row.get("last_reset") is not None else None}
        | ({"mean_weight": row["mean_weight"]} if row.get("mean_weight") is not None else {})
    )


def _from_milliseconds(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat()
