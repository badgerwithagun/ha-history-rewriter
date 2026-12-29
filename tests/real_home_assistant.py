"""Home Assistant itself, with its recorder and HTTP server, on a thread of the test process."""

import asyncio
import json
import shutil
import socket
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from build_integration_zip import build_integration_zip
from websockets.sync.client import connect


class RealHomeAssistant:
    def __init__(self, config_dir: Path, time_zone: str, recorder: dict | None = None):
        """recorder is added to the recorder's configuration."""
        self.config_dir = config_dir
        self._time_zone = time_zone
        self._recorder = recorder or {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self._port = free.getsockname()[1]
        self.url = f"http://127.0.0.1:{self._port}"
        self.websocket_url = f"ws://127.0.0.1:{self._port}/api/websocket"
        shutil.unpack_archive(build_integration_zip(config_dir), config_dir / "custom_components" / "history_rewriter")

    def __enter__(self):
        self._thread.start()
        self.run(self._start())
        return self

    def __exit__(self, *_):
        self.run(self.hass.async_stop(force=True))
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        sys.path.remove(str(self.config_dir))

    def run(self, coroutine, timeout: float = 60):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout)

    async def _start(self):
        from homeassistant import auth, bootstrap, config_entries, loader
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import recorder
        from homeassistant.setup import async_setup_component

        sys.path.insert(0, str(self.config_dir))
        self.hass = hass = HomeAssistant(str(self.config_dir))
        hass.config.skip_pip = True
        await hass.config.async_set_time_zone(self._time_zone)
        loader.async_setup(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await bootstrap.async_load_base_functionality(hass)
        hass.auth = await auth.auth_manager_from_config(hass, [], [])
        recorder.async_initialize_recorder(hass)
        config = {
            "http": {"server_host": ["127.0.0.1"], "server_port": self._port},
            "recorder": {"commit_interval": 0} | self._recorder,
        }
        for component in ("homeassistant", "http", "recorder", "websocket_api", "history", "config"):
            assert await async_setup_component(hass, component, config), component
        await hass.async_start()
        await self._recorded()
        self._stop_compiling_statistics()
        self.admin_token = await self._token("system-admin")
        self.user_token = await self._token("system-users")

    def _stop_compiling_statistics(self):
        """Every 5 minutes, which would add rows in the middle of a test."""
        from homeassistant.components.recorder import get_instance

        recorder = get_instance(self.hass)
        recorder._periodic_listener()
        recorder._periodic_listener = None

    async def _token(self, group: str) -> str:
        auth = self.hass.auth
        user = await auth.async_create_user(group, group_ids=[group])
        refresh_token = await auth.async_create_refresh_token(user, "http://test")
        return auth.async_create_access_token(refresh_token)

    def add_statistic(self, statistic_id: str, unit: str, means: dict[datetime, float]):
        self._import(statistic_id, unit, 1, [
            {"start": hour, "mean": mean, "min": mean, "max": mean} for hour, mean in means.items()
        ])

    def add_total(self, statistic_id: str, unit: str, sums: dict[datetime, float], states: list[float] | None = None):
        self._import(statistic_id, unit, 0, [
            {"start": hour, "state": state, "sum": total}
            for (hour, total), state in zip(sums.items(), states or sums.values())
        ])

    def _import(self, statistic_id: str, unit: str, mean_type: int, rows: list[dict]):
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import async_import_statistics

        async def add():
            async_import_statistics(
                self.hass,
                {"statistic_id": statistic_id, "source": "recorder", "name": None, "unit_of_measurement": unit,
                 "unit_class": None, "mean_type": mean_type, "has_sum": mean_type == 0},
                rows,
            )
            await get_instance(self.hass).async_block_till_done()

        self.run(add())

    def record_states(self, entity_id: str, states: dict[datetime, str]):
        async def record():
            for at, state in states.items():
                self.hass.states.async_set(entity_id, state, timestamp=at.timestamp())
            await self._recorded()

        self.run(record())

    def wait_until_recorded(self):
        self.run(self._recorded())

    async def _recorded(self):
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.tasks import SynchronizeTask

        await self.hass.async_block_till_done()
        # The recorder's async_block_till_done doesn't wait for an event it has taken off its queue
        committed = self._loop.create_future()
        get_instance(self.hass).queue_task(SynchronizeTask(committed))
        await committed

    def request(self, path: str, content: dict | None = None, token: str | None = None) -> tuple[int, str]:
        """GET, or POST of content; path can be a whole URL."""
        request = urllib.request.Request(path if path.startswith("http") else f"{self.url}{path}")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        if content is not None:
            request.data = json.dumps(content).encode()
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=60) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()

    def run_action(self, data: dict, token: str | None = None, action: str = "backtest") -> dict:
        """The reply to one of history_rewriter's actions run as Developer tools runs it: as a script of one action."""
        return self.command({"type": "execute_script", "sequence": [
            {"action": f"history_rewriter.{action}", "data": data, "response_variable": "service_result"},
            {"stop": "done", "response_variable": "service_result"},
        ]}, token)

    def command(self, command: dict, token: str | None = None) -> dict:
        with self.websocket(token) as connection:
            connection.send(json.dumps({"id": 1} | command))
            return json.loads(connection.recv())

    @contextmanager
    def websocket(self, token: str | None = None):
        with connect(self.websocket_url, max_size=None, proxy=None) as connection:
            connection.recv()
            connection.send(json.dumps({"type": "auth", "access_token": token or self.admin_token}))
            assert json.loads(connection.recv())["type"] == "auth_ok"
            yield connection
