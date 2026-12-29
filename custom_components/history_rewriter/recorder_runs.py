"""Runs a write on the recorder's own thread, so it compiles and records nothing until the write is done."""

import logging
from asyncio import wrap_future
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.const import SupportedDialect
from homeassistant.components.recorder.statistics import get_short_term_statistics_run_cache
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from sqlalchemy.exc import SQLAlchemyError

from .ha_history_rewriter.backup import UnreadableFileError, UnsupportedStatisticError
from .ha_history_rewriter.reader import UnknownStatisticError
from .ha_history_rewriter.recorder import RecorderError
from .ha_history_rewriter.rewrite import RewriteError
from .run_folder import RunFolder
from .session_writer import RecorderSessions

_LOGGER = logging.getLogger(__name__)
TESTED_SCHEMA_VERSIONS = (53,)
"""The recorder's tables are internal to Home Assistant, and a new version may change what a write must do."""
DATABASE_NAMES = {SupportedDialect.MYSQL: "MariaDB or MySQL", SupportedDialect.POSTGRESQL: "PostgreSQL"}


@dataclass(slots=True)
class RunTask(RecorderTask):
    """The recorder commits what it holds before it runs this."""

    folder: Path
    sessions: RecorderSessions
    work: Callable[[RunFolder], Any]
    done: Future = field(default_factory=Future)

    def run(self, instance: Recorder):
        if not self.done.set_running_or_notify_cancel():
            return
        try:
            result = self.work(RunFolder(self.folder, self.sessions))
        except BaseException as error:
            self.done.set_exception(error)
            if not isinstance(error, Exception):
                raise
            return
        try:
            # The recorder looks its latest 5-minute rows up by IDs it remembers, which may be gone
            get_short_term_statistics_run_cache(instance.hass).remove_metadata_ids(self.sessions.written_metadata_ids)
            if self.sessions.statistics_deleted:
                # It would still give a deleted statistic's metadata, and its ID
                instance.statistics_meta_manager.reset()
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "The run is committed, but recent statistics may be missing until Home Assistant is restarted"
            )
        finally:
            self.done.set_result(result)


def uses_external_database(hass: HomeAssistant) -> bool:
    return get_instance(hass).dialect_name != SupportedDialect.SQLITE


def external_database_warning(hass: HomeAssistant) -> str | None:
    """What a run leaves out if the recorder isn't on SQLite."""
    if not uses_external_database(hass):
        return None
    dialect = get_instance(hass).dialect_name
    return (
        f"Home Assistant's recorder uses an external database ({DATABASE_NAMES.get(dialect, 'not SQLite')}), where "
        "History Rewriter changes only hourly statistics. Recorded states and 5-minute statistics, which Home Assistant "
        "keeps for 10 days by default, stay as they are, and a run to now ends at the last whole hour."
    )


def write_refusal(hass: HomeAssistant) -> str | None:
    """Why this Home Assistant's recorder can't be written to."""
    recorder = get_instance(hass)
    if recorder.migration_in_progress:
        return "The recorder's database is being upgraded: try again when that is done"
    if recorder.schema_version not in TESTED_SCHEMA_VERSIONS:
        return (
            f"This version of History Rewriter hasn't been tested with version {recorder.schema_version} of the "
            "recorder's database, so it won't write to it: look for an update"
        )
    return None


async def async_write(hass: HomeAssistant, folder: Path, work: Callable[[RunFolder], Any]) -> Any:
    if refusal := write_refusal(hass):
        raise ServiceValidationError(refusal)
    recorder = get_instance(hass)
    task = RunTask(folder, RecorderSessions(recorder.get_session), work)
    recorder.queue_task(task)
    with _as_action_errors():
        return await wrap_future(task.done)


async def async_read(hass: HomeAssistant, folder: Path, work: Callable[[RunFolder], Any]) -> Any:
    """For work that writes nothing to the recorder."""
    recorder = get_instance(hass)
    with _as_action_errors():
        return await recorder.async_add_executor_job(work, RunFolder(folder, RecorderSessions(recorder.get_session)))


@contextmanager
def _as_action_errors():
    try:
        yield
    except (
        RewriteError, RecorderError, UnknownStatisticError, UnreadableFileError, UnsupportedStatisticError
    ) as error:
        raise ServiceValidationError(str(error)) from error
    except (SQLAlchemyError, OSError) as error:
        _LOGGER.exception("The run failed, and changed no history")
        raise HomeAssistantError(f"The run failed, and changed no history: {error}") from error
