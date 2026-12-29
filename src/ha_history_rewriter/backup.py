"""Backups of a statistic's hourly rows, in the shape recorder.import_statistics takes."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from .reader import HistoryReader, UnknownStatisticError
from .recorder import RecorderError, RecorderTables, Snapshot, is_first_format, saved_snapshot

if TYPE_CHECKING:
    from .writer import HistoryWriter

ROW_FIELDS = ("mean", "min", "max", "state", "sum")
CIRCULAR_MEAN = 2


class UnsupportedStatisticError(Exception):
    pass


class UnsupportedVersionError(Exception):
    pass


class UnreadableFileError(Exception):
    pass


def require_replaceable(writer: HistoryWriter, statistic_id: str):
    if refusal := writer.refusal(statistic_id):
        raise UnsupportedVersionError(refusal)


def export_statistic(
    reader: HistoryReader,
    statistic_id: str,
    period_start: datetime,
    period_end: datetime,
    tables: RecorderTables | None = None,
) -> dict:
    """The statistic's hourly rows, as a backup.

    With the recorder's tables, its 5-minute rows and its entity's recorded states go in the backup's recorder.
    An entity with recorded states and no statistics, such as a binary sensor, gets a backup of its states alone:
    metadata null and no rows.
    """
    exported_at = datetime.now(timezone.utc)
    try:
        ha_metadata, rows = read_statistic(reader, statistic_id, period_start, period_end)
    except UnknownStatisticError:
        if tables is None:
            raise
        return _states_only_backup(reader, statistic_id, exported_at, period_start, period_end, tables)
    backup = {
        "statistic_id": statistic_id,
        "exported_at": exported_at.isoformat(),
        "ha_version": reader.ha_version,
        "metadata": {
            "statistic_id": statistic_id,
            "source": ha_metadata["source"],
            "name": ha_metadata["name"],
            "unit_of_measurement": ha_metadata["statistics_unit_of_measurement"],
            "mean_type": ha_metadata["mean_type"],
            "has_sum": ha_metadata["has_sum"],
            "unit_class": ha_metadata["unit_class"],
        },
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "rows": rows,
    }
    if tables is not None:
        backup["recorder"] = tables.snapshot(statistic_id, period_start, period_end).to_json()
    return backup


def _states_only_backup(
    reader: HistoryReader,
    entity_id: str,
    exported_at: datetime,
    period_start: datetime,
    period_end: datetime,
    tables: RecorderTables,
) -> dict:
    snapshot = tables.snapshot(entity_id, period_start, period_end)
    # A period an earlier restore left empty can still be exported while the entity has states after it
    if not snapshot.states and tables.latest_state(entity_id) is None:
        raise UnknownStatisticError(f"No statistics or recorded states found for {entity_id}")
    return {
        "statistic_id": entity_id,
        "exported_at": exported_at.isoformat(),
        "ha_version": reader.ha_version,
        "metadata": None,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "rows": [],
        "recorder": snapshot.to_json(),
    }


def is_states_only(backup: dict) -> bool:
    """A backup of an entity's recorded states alone: it has no statistics."""
    return backup.get("metadata") is None


def absent_backup(writer: HistoryWriter, backup: dict) -> dict:
    """What restoring backup replaces when its statistic has been deleted: the statistic, absent.

    Restoring it deletes the statistic again, once the backup's period is all it holds.
    """
    return {
        "statistic_id": backup["statistic_id"],
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "ha_version": writer.ha_version,
        "metadata": backup["metadata"],
        "period_start": backup["period_start"],
        "period_end": backup["period_end"],
        "rows": [],
        "absent": True,
    }


def is_absent(backup: dict) -> bool:
    """A backup of a statistic that didn't exist, made by restoring it: see absent_backup."""
    return backup.get("absent", False)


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
    reader: HistoryReader, statistic_id: str, period_start: datetime, period_end: datetime
) -> tuple[dict, list[dict]]:
    """The statistic's metadata, and its hourly rows in its statistics unit, shaped for import."""
    ha_metadata = reader.get_statistics_metadata(statistic_id)
    unit_class = ha_metadata["unit_class"]
    units_wanted = {unit_class: ha_metadata["statistics_unit_of_measurement"]} if unit_class is not None else None
    rows = reader.statistics_during_period(statistic_id, period_start, period_end, units_wanted)
    return ha_metadata, [_row_for_import(row) for row in rows]


def restore(
    writer: HistoryWriter,
    backup: dict,
    log_file: Path | PendingLog | None = None,
    *,
    with_recent: bool | None = None,
) -> dict:
    """Replaces the backup's period with its rows, so hours it had no row for end up empty.

    with_recent, by default if the writer reaches them, puts the period's 5-minute rows and recorded states back too.
    A backup of recorded states alone (is_states_only) needs them, and puts back only those.
    The log entry is appended to log_file, if given, and returned.
    """
    states_only = is_states_only(backup)
    if with_recent is None:
        with_recent = writer.tables is not None
    if states_only and not with_recent:
        raise RecorderError(f"{backup_id(backup)} holds only recorded states: restore it with the recorder's database")
    if with_recent and "recorder" not in backup:
        raise RecorderError(f"{backup_id(backup)} was exported without the recorder's database")
    statistic_id = backup["statistic_id"]
    added = deleted = False
    exists = states_only or statistic_exists(writer, statistic_id)
    if not exists or is_absent(backup):
        require_adds_and_deletes(writer, statistic_id)
    if not exists:
        if is_absent(backup):
            # Already deleted again: only the states can differ
            states_only = True
        else:
            # Deleted since the backup: it comes back with the backup's metadata
            backup = _added_back(writer, backup, with_recent)
            added = True
    if states_only:
        if with_recent:
            writer.tables.replace(saved_snapshot(writer.tables, backup))
    else:
        require_replaceable(writer, statistic_id)
        replace_from_backup(writer, backup, saved_snapshot(writer.tables, backup) if with_recent else None)
        if is_absent(backup) and not writer.holds_rows(statistic_id):
            writer.delete_statistic(statistic_id)
            deleted = True
    log_entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "action": "restore",
        "statistic_id": backup["statistic_id"],
        "period_start": backup["period_start"],
        "period_end": backup["period_end"],
        "row_count": len(backup["rows"]),
        "backup": backup_id(backup),
    }
    if added:
        log_entry["statistic_added"] = True
    if deleted:
        log_entry["statistic_deleted"] = True
    if states_only:
        log_entry["states_only"] = True
    elif (name := writer.stored_name(backup["metadata"])) != backup["metadata"]["name"]:
        log_entry["name_changed"] = {"from": backup["metadata"]["name"], "to": name}
    if log_file is not None:
        append_to_log(log_file, log_entry)
    return log_entry


def require_adds_and_deletes(writer: HistoryWriter, statistic_id: str):
    if not writer.adds_and_deletes_statistics:
        raise UnsupportedStatisticError(
            f"{statistic_id} was deleted, or is deleted by this backup: only the integration's restore action can "
            "add or delete a statistic"
        )


def statistic_exists(writer: HistoryWriter, statistic_id: str) -> bool:
    try:
        writer.get_statistics_metadata(statistic_id)
    except UnknownStatisticError:
        return False
    return True


def _added_back(writer: HistoryWriter, backup: dict, with_recent: bool) -> dict:
    """Adds the statistic with the backup's metadata, under its old ID if that is free.

    Returns the backup, its 5-minute rows under the ID the statistic was given, and without their own IDs: those went
    with the statistic, and may be another's rows now.
    """
    saved = backup.get("recorder") if with_recent else None
    saved_rows = [] if saved is None or is_first_format(saved) else saved["five_minute_rows"]
    metadata_id = writer.add_statistic(backup["metadata"], saved_rows[0]["metadata_id"] if saved_rows else None)
    if not saved_rows:
        return backup
    return backup | {"recorder": saved | {"five_minute_rows": [
        {name: value for name, value in row.items() if name != "id"} | {"metadata_id": metadata_id} for row in saved_rows
    ]}}


def replace_from_backup(writer: HistoryWriter, backup: dict, recent: Snapshot | None):
    start, end = (datetime.fromisoformat(backup[time]) for time in ("period_start", "period_end"))
    writer.replace_period(backup["metadata"], start, end, backup["rows"], recent)


def _row_for_import(row: dict) -> dict:
    return (
        {"start": _from_milliseconds(row["start"])}
        | {name: row.get(name) for name in ROW_FIELDS}
        | {"last_reset": _from_milliseconds(row["last_reset"]) if row.get("last_reset") is not None else None}
        | ({"mean_weight": row["mean_weight"]} if row.get("mean_weight") is not None else {})
    )


def _from_milliseconds(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat()
