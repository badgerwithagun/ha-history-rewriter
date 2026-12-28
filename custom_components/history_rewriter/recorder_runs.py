"""Runs a write on the recorder's own thread, so it compiles and records nothing until the write is done."""

import logging
import sqlite3
from asyncio import wrap_future
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.statistics import get_short_term_statistics_run_cache
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.components.recorder.util import dburl_to_path
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .ha_history_rewriter.backup import UnreadableFileError, UnsupportedStatisticError
from .ha_history_rewriter.reader import UnknownStatisticError
from .ha_history_rewriter.recorder import RecorderError
from .ha_history_rewriter.rewrite import RewriteError
from .ha_history_rewriter.run_folder import RunFolder

_LOGGER = logging.getLogger(__name__)
TESTED_SCHEMA_VERSIONS = (53,)
"""The recorder's tables are internal to Home Assistant, and a new version may change what a write must do."""


@dataclass(slots=True)
class RunTask(RecorderTask):
    """The recorder commits what it holds before it runs this."""

    run_folder: RunFolder
    work: Callable[[RunFolder], Any]
    done: Future = field(default_factory=Future)

    def run(self, instance: Recorder):
        if not self.done.set_running_or_notify_cancel():
            return
        try:
            result = self.work(self.run_folder)
        except BaseException as error:
            self.done.set_exception(error)
            if not isinstance(error, Exception):
                raise
            return
        try:
            # The recorder looks its latest 5-minute rows up by IDs it remembers, which may be gone
            get_short_term_statistics_run_cache(instance.hass).remove_metadata_ids(self.run_folder.written_metadata_ids)
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "The run is committed, but recent statistics may be missing until Home Assistant is restarted"
            )
        finally:
            self.done.set_result(result)


def is_sqlite(hass: HomeAssistant) -> bool:
    return get_instance(hass).dialect_name == "sqlite"


def write_refusal(hass: HomeAssistant) -> str | None:
    """Why this Home Assistant's recorder can't be written to."""
    recorder = get_instance(hass)
    if not is_sqlite(hass):
        return f"Only a SQLite recorder database can be written to, and this one is {recorder.dialect_name}"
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
    task = RunTask(_run_folder(hass, folder), work)
    get_instance(hass).queue_task(task)
    with _as_action_errors():
        return await wrap_future(task.done)


async def async_read(hass: HomeAssistant, folder: Path, work: Callable[[RunFolder], Any]) -> Any:
    """For work that writes nothing to the recorder."""
    if not is_sqlite(hass):
        raise ServiceValidationError(write_refusal(hass))
    with _as_action_errors():
        return await get_instance(hass).async_add_executor_job(work, _run_folder(hass, folder))


def _run_folder(hass: HomeAssistant, folder: Path) -> RunFolder:
    return RunFolder(folder, Path(dburl_to_path(get_instance(hass).db_url)), __version__)


@contextmanager
def _as_action_errors():
    try:
        yield
    except (
        RewriteError, RecorderError, UnknownStatisticError, UnreadableFileError, UnsupportedStatisticError
    ) as error:
        raise ServiceValidationError(str(error)) from error
    except (sqlite3.Error, OSError) as error:
        _LOGGER.exception("The run failed, and changed no history")
        raise HomeAssistantError(f"The run failed, and changed no history: {error}") from error
