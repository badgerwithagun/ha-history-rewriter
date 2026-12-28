"""Runs replays in a separate process, one at a time: see ha_history_rewriter/replay_process.py."""

import asyncio
import json
import logging
import os
import struct
import sys
from asyncio.subprocess import PIPE, Process
from contextlib import contextmanager
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.json import json_bytes

from .history_reads import async_answer

_LOGGER = logging.getLogger(__name__)

LENGTH = struct.Struct(">I")
START = "import sys; sys.path[:] = sys.argv[1:]; from ha_history_rewriter.replay_process import main; main()"
PASSED_ON = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "LD_LIBRARY_PATH", "LD_PRELOAD", "MALLOC_CONF")
"""Environment variables a replay gets: Home Assistant's own can hold tokens."""
LOG_KEPT = 4000


class Replays:
    def __init__(self, hass: HomeAssistant):
        self._hass = hass
        self._running: str | None = None
        self._progress = ""
        self._process: Process | None = None
        self._stopping = False

    @contextmanager
    def only_run(self, name: str):
        """Keeps other runs out."""
        if self._stopping:
            raise ServiceValidationError("History Rewriter is stopping")
        if self._running:
            raise ServiceValidationError(f"{self._running} is running{self._progress}: try again later")
        self._running, self._progress = name, ""
        try:
            yield
        finally:
            self._running = None

    async def async_stop(self):
        self._stopping = True
        if self._process:
            _kill(self._process)
            await self._process.wait()

    async def async_replay(self, request: dict) -> dict:
        """Only within only_run."""
        self._process = process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", START, *sys.path, str(Path(__file__).parent),
            stdin=PIPE, stdout=PIPE, stderr=PIPE,
            env={name: os.environ[name] for name in PASSED_ON if name in os.environ},
        )
        log = asyncio.create_task(_last_output(process.stderr))
        try:
            if self._stopping:
                _kill(process)
            await _send(process, json_bytes(request))
            return await self._async_converse(process)
        except (asyncio.IncompleteReadError, ConnectionError):
            if self._stopping:
                raise HomeAssistantError("The replay was stopped before it finished") from None
            await process.wait()
            _LOGGER.error("The replay process ended with code %s:\n%s", process.returncode, await log)
            raise HomeAssistantError("The replay failed: Home Assistant's log has the details") from None
        finally:
            self._process = None
            _kill(process)
            await process.wait()
            await log

    async def _async_converse(self, process: Process) -> dict:
        while True:
            message = await _receive(process)
            match message["type"]:
                case "command":
                    await _send(process, await async_answer(self._hass, message["command"]))
                case "progress":
                    self._progress = f", {message['hours_done']:,} of {message['hours']:,} hours done"
                case "error":
                    raise ServiceValidationError(message["error"])
                case "result":
                    return message["result"]


async def _send(process: Process, content: bytes):
    process.stdin.write(LENGTH.pack(len(content)) + content)
    await process.stdin.drain()


async def _receive(process: Process) -> dict:
    [length] = LENGTH.unpack(await process.stdout.readexactly(LENGTH.size))
    return json.loads(await process.stdout.readexactly(length))


async def _last_output(stream: asyncio.StreamReader) -> str:
    """Read throughout, as a full pipe would block the process."""
    output = b""
    while chunk := await stream.read(LOG_KEPT):
        output = (output + chunk)[-LOG_KEPT:]
    return output.decode(errors="replace")


def _kill(process: Process):
    if process.returncode is None:
        process.kill()
