"""A replay in a process of its own, which reads history through whoever started it.

Rendering the past freezes the clock and fakes states, which would affect every live entity inside Home Assistant.

Each message, either way over standard input and output, is a 4-byte big-endian length and that much JSON. The first
to arrive is the request. After it, this process sends "command" messages, each answered with the command's result,
and "progress" messages, then ends with one "result" or "error" message.
"""

import json
import os
import struct
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from zoneinfo import ZoneInfo

import yaml

from .backtest import backtest
from .backtest_errors import BacktestError, MissingInputError, TemplateFileError
from .reader import CommandReader, UnknownStatisticError
from .plan_json import plan_to_json
from .replay_inputs import replay_inputs
from .rewrite import EnergyCost, RewriteError, UtilityMeter, plan_rewrite
from .settings import parse_settings
from .template_sensor import load_template_sensor

LENGTH = struct.Struct(">I")
PROGRESS_INTERVAL = 1.0


class Pipe(CommandReader):
    def __init__(self, incoming: BinaryIO, outgoing: BinaryIO):
        self._incoming = incoming
        self._outgoing = outgoing
        self._progress_sent_at = 0.0

    def receive(self):
        [length] = LENGTH.unpack(self._read(LENGTH.size))
        return json.loads(self._read(length))

    def send(self, message: dict):
        content = json.dumps(message).encode()
        self._outgoing.write(LENGTH.pack(len(content)) + content)
        self._outgoing.flush()

    def send_progress(self, hours_done: int, hours: int):
        if time.monotonic() - self._progress_sent_at >= PROGRESS_INTERVAL:
            self._progress_sent_at = time.monotonic()
            self.send({"type": "progress", "hours_done": hours_done, "hours": hours})

    def _command(self, command_type: str, **fields):
        self.send({"type": "command", "command": {"type": command_type, **fields}})
        return self.receive()

    def _read(self, length: int) -> bytes:
        content = self._incoming.read(length)
        if len(content) < length:
            raise EOFError("The process that started this replay has gone")
        return content


def main():
    # Home Assistant shares the machine, and must stay responsive
    os.nice(10)
    pipe = Pipe(sys.stdin.buffer, os.fdopen(os.dup(sys.stdout.fileno()), "wb"))
    # Anything printed would corrupt the messages
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    try:
        request = pipe.receive()
        replay = {"backtest": _backtest, "rewrite": _plan_rewrite}[request["action"]]
        pipe.send({"type": "result", "result": replay(pipe, request)})
    except MissingInputError as error:
        pipe.send({
            "type": "error", "missing_inputs": list(error.entity_ids),
            "error": f"No statistics, setting or current state for {', '.join(error.entity_ids)}: "
                     "give each a state in settings",
        })
    except (BacktestError, RewriteError, UnknownStatisticError, yaml.YAMLError) as error:
        pipe.send({"type": "error", "error": str(error)})


def _backtest(pipe: Pipe, request: dict) -> dict:
    template, start, end, options = _inputs(pipe, request, request["compare_with"])
    result = backtest(pipe, template, start, end, compare_with=request["compare_with"], **options)
    return {"summary": result.summary, "report": result.html_report()}


def _plan_rewrite(pipe: Pipe, request: dict) -> dict:
    """The plan is JSON text of its own, so whoever applies it can read it off Home Assistant's event loop."""
    template, start, end, options = _inputs(pipe, request)
    derived = [UtilityMeter(statistic_id, cycle) for statistic_id, cycle in request["utility_meters"].items()] + [
        EnergyCost(statistic_id, **{"price_entity" if isinstance(price, str) else "price": price})
        for statistic_id, price in request["energy_costs"].items()
    ]
    plan = plan_rewrite(pipe, template, start, end if request["end"] else None, derived=derived, **options)
    return {
        "summary": plan.backtest.summary, "report": plan.backtest.html_report(), "chart": plan.backtest.chart_lines(),
        "unit": pipe.get_statistics_metadata(plan.target.statistic_id)["statistics_unit_of_measurement"],
        "template_sha256": plan.template_sha256, "plan": plan_to_json(plan),
    }


def _inputs(pipe: Pipe, request: dict, compare_with: str | None = None) -> tuple[str, datetime, datetime, dict]:
    time_zone = ZoneInfo(pipe.get_config()["time_zone"])
    template = request["template"]
    if template is not None:
        template = template if isinstance(template, str) else json.dumps(template)
        _require_unrendered(template, request["sensor"])
    template, start, end = replay_inputs(
        pipe, Path(request["config_dir"]), request["sensor"], template,
        _time(request["start"], time_zone), _time(request["end"], time_zone), compare_with,
    )
    return template, start, end, {
        "settings": parse_settings(request["settings"], time_zone), "sensor": request["sensor"],
        "statistics_only": request["statistics_only"], "on_progress": pipe.send_progress,
    }


def _time(text: str | None, time_zone: ZoneInfo) -> datetime | None:
    if text is None:
        return None
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=time_zone)


def _require_unrendered(template: str, sensor: str):
    """Home Assistant renders templates in an action's data before the action sees them."""
    state = str(load_template_sensor(template, sensor).state)
    if "{{" not in state and "{%" not in state:
        raise TemplateFileError(
            f"The template given for {sensor} has the fixed state {state!r}. Home Assistant renders templates in an "
            "action's data before running it: put {% raw %} before the YAML and {% endraw %} after it"
        )
