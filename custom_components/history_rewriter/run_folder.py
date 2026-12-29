"""Runs that write in one transaction, with a folder that holds their backups and log.

The files are the command line's: either can undo the other's runs.
"""

import logging
import os
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .ha_history_rewriter.backup import (
    PendingLog, UnreadableFileError, absent_backup, append_to_log, backup_id, export_statistic, is_absent,
    is_states_only, read_backups, read_log, restore, statistic_exists, write_backup,
)
from .ha_history_rewriter.hours import on_the_hour
from .ha_history_rewriter.reader import UnknownStatisticError, first_hour
from .ha_history_rewriter.recorder import RecorderError, RecorderTables, is_first_format, saved_snapshot
from .ha_history_rewriter.remap import RemapPlan, RemapResult, apply_remap, plan_remap, preview_remap
from .ha_history_rewriter.rewrite import (
    COMPILED_AFTER, RewriteError, RewritePlan, StatisticWrite, apply_rewrite, last_settled_hour, preview_rewrite, run_of,
    undo,
)
from .session_writer import RecorderSessions, SessionWriter

_LOGGER = logging.getLogger(__name__)
LOG_NAME = "rewrites.jsonl"
NAMES_SHOWN = 5
BACKUP_FIELDS = {"statistic_id", "exported_at", "metadata", "period_start", "period_end", "rows"}
_being_written: set[Path] = set()
"""Listing the backups goes on during a run, whose own backup can't be read yet."""


@dataclass(frozen=True)
class BackupFile:
    name: str
    made_at: str | None = None
    statistics: list[dict] = field(default_factory=list)
    """The backup_counts of each."""
    made_by: str | None = None
    """rewrite or remap. None for an export, or what a restore replaced."""
    undone: bool = False
    error: str | None = None
    """Why it can't be read."""


class RunFolder:
    def __init__(self, path: Path, sessions: RecorderSessions):
        self._path = path
        self._sessions = sessions

    def preview(self, plan: RewritePlan) -> list[StatisticWrite]:
        with self._sessions.read() as writer:
            return preview_rewrite(plan, writer)

    def rewrite(self, plan: RewritePlan) -> tuple[str, list[StatisticWrite]]:
        """Returns the backup's name too."""
        with self._new_backup(plan.target.statistic_id) as (name, stream):
            with self._run("rewrite", name) as (writer, log):
                writes = apply_rewrite(plan, writer, backup=stream, log_file=log)
                os.fsync(stream.fileno())
        return name, writes

    def preview_remap(
        self, table: str, statistic_id: str, start: datetime | None, end: datetime | None, sums: list[str]
    ) -> RemapResult:
        with self._sessions.read() as writer:
            return preview_remap(_plan_remap(writer, table, statistic_id, start, end, sums))

    def remap(
        self, table: str, statistic_id: str, start: datetime | None, end: datetime | None, sums: list[str]
    ) -> tuple[str, RemapResult]:
        """Returns the backup's name too. Planned in the write's own transaction, so the plan can't be out of date."""
        with self._new_backup(statistic_id) as (name, stream):
            with self._run("remap", name) as (writer, log):
                plan = _plan_remap(writer, table, statistic_id, start, end, sums)
                result = apply_remap(plan, writer, backup=stream, log_file=log)
                os.fsync(stream.fileno())
        return name, result

    def undo(self, name: str) -> list[dict]:
        """Returns the backups it put back."""
        backups = self._backups(name)
        if not self._log.is_file():
            raise RewriteError(f"There is no log at {self._log}, which undo needs")
        with self._run("undo", name) as (writer, log):
            if writer.tables is None and any("recorder" in backup for backup in backups):
                raise RewriteError(
                    f"{name} holds recorded states and 5-minute statistics, which can't be put back in an external "
                    "database: restore it instead, for its hourly statistics alone"
                )
            for backup in backups:
                undo(writer, backup, log)
        return backups

    def export(self, statistic_id: str, start: datetime | None = None, end: datetime | None = None) -> tuple[str, dict]:
        """Returns the backup and its name. By default, all of the statistic's history, to the last hour compiled."""
        with self._sessions.read() as writer:
            writer.get_statistics_metadata(statistic_id)
            end = end or (datetime.now(timezone.utc) - COMPILED_AFTER).replace(minute=0, second=0, microsecond=0)
            if (start := start or first_hour(writer, statistic_id, end)) is None:
                raise UnknownStatisticError(f"{statistic_id} has no statistics before {end.isoformat()}: give a start")
            start = on_the_hour("The period's start", start, RewriteError)
            end = on_the_hour("The period's end", end, RewriteError)
            if start >= end:
                raise RewriteError(f"The period's start, {start.isoformat()}, must be before its end, {end.isoformat()}")
            backup = export_statistic(writer, statistic_id, start, end, writer.tables)
        with self._new_backup(statistic_id) as (name, stream):
            write_backup(backup, stream)
        return name, backup

    def restore(self, name: str) -> tuple[str, list[dict]]:
        """Returns the name of a new backup of what it replaced, and the backups it put back."""
        backups = self._backups(name)
        with self._new_backup(backups[0]["statistic_id"]) as (replaced, stream):
            with self._run("restore", name) as (writer, log):
                if writer.tables is None and any(is_states_only(backup) for backup in backups):
                    raise RecorderError(
                        f"{name} holds only recorded states, which can't be put back in an external database"
                    )
                for backup in backups:
                    start, end = (datetime.fromisoformat(backup[time]) for time in ("period_start", "period_end"))
                    exists = is_states_only(backup) or statistic_exists(writer, backup["statistic_id"])
                    if not exists and not is_absent(backup):
                        _require_not_moved(writer, backup)
                    if not _holds_own_states(backup, writer.tables):
                        # Another sensor's, if the backup was moved from it, or not for an external database
                        backup.pop("recorder", None)
                    if exists:
                        replaces = export_statistic(writer, backup["statistic_id"], start, end, writer.tables)
                    else:
                        replaces = absent_backup(writer, backup)
                    if "recorder" in backup:
                        # A run to now's backup holds 5-minute rows and states past the period's last hour
                        recent_end = max(end, saved_snapshot(writer.tables, backup).end)
                        replaces["recorder"] = writer.tables.snapshot(backup["statistic_id"], start, recent_end).to_json()
                    write_backup(replaces, stream)
                    restore(writer, backup, log, with_recent="recorder" in backup)
                os.fsync(stream.fileno())
        return replaced, backups

    def newest(self, count: int) -> tuple[list[BackupFile], int]:
        """The newest backup files, and how many there are in all."""
        entries = read_log(self._log) if self._log.is_file() else []
        names = self._names()
        files = []
        for name in names[:count]:
            try:
                stat = (self._path / name).stat()
                file = _summary(self._path / name, stat.st_mtime_ns, stat.st_size)
            except FileNotFoundError:
                # Deleted since it was listed
                continue
            if file.error is None:
                made_by, undone = run_of(entries, file.statistics[0] | {"exported_at": file.made_at})
                file = replace(file, made_by=made_by, undone=undone)
            files.append(file)
        return files, len(names)

    def _names(self) -> list[str]:
        """The files that may be backups, newest first."""
        modified = {}
        for file in self._path.glob("*.json*"):
            if file.name != LOG_NAME and file not in _being_written:
                with suppress(FileNotFoundError):
                    modified[file.name] = file.stat().st_mtime
        return sorted(modified, key=modified.get, reverse=True)

    @property
    def _log(self) -> Path:
        return self._path / LOG_NAME

    @contextmanager
    def _run(self, kind: str, backup_name: str):
        """Its log entries are added once its transaction is committed.

        The entry before the commit holds them too: if Home Assistant dies around the commit, the next run adds them,
        or not, by whether the history changed.
        """
        self._path.mkdir(parents=True, exist_ok=True)
        log = PendingLog(self._log)
        about_to_commit = False
        try:
            with self._sessions.write() as writer:
                self._finish_log(writer)
                yield writer, log
                with self._log.open("a") as file:
                    append_to_log(self._log, _entry("committing", run=kind, file=backup_name, entries=log.entries))
                    about_to_commit = True
                    os.fsync(file.fileno())
        except BaseException:
            if about_to_commit:
                append_to_log(self._log, _entry("rolled_back", run=kind, file=backup_name))
            raise
        try:
            append_to_log(self._log, *log.entries)
        except OSError:
            _LOGGER.warning("Couldn't add this run to %s: the next run will", self._log, exc_info=True)

    def _finish_log(self, writer: SessionWriter):
        entries = read_log(self._log) if self._log.is_file() else []
        logged = []
        while entries and entries[-1]["action"] != "committing":
            logged.insert(0, entries.pop())
        if not entries:
            return
        last = entries[-1]
        if logged:
            if logged == last["entries"][:len(logged)]:
                # Only a committed run's entries are logged, and the crash cut them short
                append_to_log(self._log, *last["entries"][len(logged):])
            return
        remap_backups = {entry.get("backup") for entry in [*entries, *last["entries"]] if entry["action"] == "remap"}
        try:
            held = [
                _holds(writer, backup, made_by_remap=backup_id(backup) in remap_backups)
                for backup in self._backups(last["file"])
            ]
        except (RewriteError, RecorderError, UnknownStatisticError, UnreadableFileError):
            held = [None]
        holds_backups = False if False in held else None if None in held else True
        if holds_backups is None:
            append_to_log(self._log, _entry("outcome_unknown", run=last["run"], file=last["file"]))
        elif holds_backups == (last["run"] not in ("rewrite", "remap")):
            append_to_log(self._log, *last["entries"])
        else:
            append_to_log(self._log, _entry("rolled_back", run=last["run"], file=last["file"]))

    @contextmanager
    def _new_backup(self, statistic_id: str):
        """Removed if the run fails, as nothing was written."""
        self._path.mkdir(parents=True, exist_ok=True)
        path = self._path / f"{statistic_id}_{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}Z.jsonl"
        _being_written.add(path)
        try:
            with path.open("x") as stream:
                try:
                    yield path.name, stream
                except BaseException:
                    path.unlink()
                    raise
        finally:
            _being_written.discard(path)

    def _backups(self, name: str) -> list[dict]:
        path = self._path / name
        if Path(name).name != name or name == LOG_NAME or not path.is_file():
            names = self._names()[:NAMES_SHOWN]
            raise RewriteError(
                f"There is no backup {name} in {self._path}"
                + (f". The newest are {', '.join(names)}" if names else ", which has none")
            )
        return _read_file(path)


def _read_file(path: Path) -> list[dict]:
    try:
        backups = read_backups(path.read_text())
    except ValueError as error:
        raise UnreadableFileError(f"{path} isn't a backup: {error}") from error
    if not backups:
        raise RewriteError(f"{path} holds no backups")
    for backup in backups:
        if not isinstance(backup, dict) or not BACKUP_FIELDS <= backup.keys():
            raise UnreadableFileError(f"{path} isn't a backup: each needs {', '.join(sorted(BACKUP_FIELDS))}")
    return backups


@lru_cache(maxsize=1000)
def _summary(path: Path, _modified: int, _size: int) -> BackupFile:
    """Kept until the file changes, as reading all its history takes long. Without the run that made it."""
    try:
        backups = _read_file(path)
    except (RewriteError, UnreadableFileError) as error:
        return BackupFile(path.name, error=str(error))
    return BackupFile(path.name, backups[0]["exported_at"], [backup_counts(backup) for backup in backups])


def backup_counts(backup: dict) -> dict:
    recorder = backup.get("recorder", {})
    return {
        **{name: backup[name] for name in ("statistic_id", "period_start", "period_end")},
        "hours": len(backup["rows"]),
        "five_minute_rows": len(recorder.get("five_minute_rows", [])),
        "states": len(recorder.get("states", [])),
    }


def _plan_remap(
    writer: SessionWriter, table: str, statistic_id: str, start: datetime | None, end: datetime | None, sums: list[str]
) -> RemapPlan:
    writer.get_statistics_metadata(statistic_id)
    now = datetime.now(timezone.utc)
    if (start := start or first_hour(writer, statistic_id, end or now)) is None:
        raise UnknownStatisticError(f"{statistic_id} has no statistics before {(end or now).isoformat()}: give a start")
    if end is None and writer.tables is None:
        end = last_settled_hour(now)
    return plan_remap(writer, table, statistic_id, start, end, sums=sums, tables=writer.tables, now=now)


def _entry(action: str, **fields) -> dict:
    return {"time": datetime.now(timezone.utc).isoformat(), "action": action} | fields


def _holds(writer: SessionWriter, backup: dict, made_by_remap: bool) -> bool | None:
    """Whether the history is as the backup has it. None if it can't be told, as some has been purged since."""
    start, end = (datetime.fromisoformat(backup[time]) for time in ("period_start", "period_end"))
    # A backup of states alone has no hourly rows, and its entity no statistics to export them from
    if not is_states_only(backup):
        if not statistic_exists(writer, backup["statistic_id"]):
            # Restoring an absent backup can delete it. Otherwise it has been deleted or renamed since.
            if not is_absent(backup):
                return None
        elif export_statistic(writer, backup["statistic_id"], start, end)["rows"] != backup["rows"]:
            return False
    if not _holds_own_states(backup, writer.tables):
        return True
    saved = saved_snapshot(writer.tables, backup)
    current = writer.tables.snapshot(saved.statistic_id, saved.start, saved.end)
    if made_by_remap:
        # A remap to now ends within 5 minutes that the recorder compiles later
        exported_at = datetime.fromisoformat(backup["exported_at"]).timestamp()
        for snapshot in (saved, current):
            snapshot.five_minute_rows = [row for row in snapshot.five_minute_rows if row["created_ts"] <= exported_at]
    purged = False
    for name, columns in (
        ("states", ("last_updated_ts", "state")),
        ("five_minute_rows", ("start_ts", "mean", "min", "max", "state", "sum")),
    ):
        old, now = (
            [[row[column] for column in columns] for row in getattr(snapshot, name)] for snapshot in (saved, current)
        )
        # The recorder purges the oldest first
        if now != old[len(old) - len(now):]:
            return False
        purged = purged or len(now) < len(old)
    return None if purged else True


def _require_not_moved(writer: SessionWriter, backup: dict):
    """A statistic is only added back from its own backup: its recorded states are no other entity's.

    Its 5-minute rows can't tell: another statistic may have been given its ID since. A backup without states can't
    be told apart, nor one from SQLite in an external database, where its IDs can be anyone's.
    """
    saved = backup.get("recorder")
    if saved is None or is_first_format(saved) or writer.tables is None:
        return
    statistic_id = backup["statistic_id"]
    others = {writer.entity_of_states(state["metadata_id"]) for state in saved["states"]}
    if others := sorted(other for other in others if other not in (None, statistic_id)):
        raise RewriteError(
            f"{statistic_id} has no statistics to restore into, and the backup's states are {', '.join(others)}'s: "
            "it was moved from another sensor. Only a statistic's own backup adds it back"
        )


def _holds_own_states(backup: dict, tables: RecorderTables | None) -> bool:
    saved = backup.get("recorder")
    if saved is None or tables is None:
        return False
    statistic_id = backup["statistic_id"]
    if is_first_format(saved):
        return saved["statistic_id"] == statistic_id
    state = tables.latest_state(statistic_id)
    statistic = tables.find_statistic(statistic_id)
    # A deleted statistic's rows are given the ID it gets when it is added back
    metadata_ids = {statistic["id"]} if statistic else {row["metadata_id"] for row in saved["five_minute_rows"][:1]}
    return (
        saved["statistic_id"] == statistic_id
        and all(row["metadata_id"] in metadata_ids for row in saved["five_minute_rows"])
        and all(state and saved_state["metadata_id"] == state["metadata_id"] for saved_state in saved["states"])
    )
