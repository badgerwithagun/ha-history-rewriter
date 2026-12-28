"""What a replay runs on when it isn't told: the sensor's own definition, and all of its history."""

from datetime import datetime, timezone
from pathlib import Path

from .backtest_errors import BacktestError
from .config_folder import find_template
from .reader import HistoryReader, first_hour
from .template_sensor import load_template_sensor


def replay_inputs(
    reader: HistoryReader,
    config_dir: Path,
    sensor: str | None,
    template: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    compare_with: str | None = None,
) -> tuple[str, datetime, datetime]:
    """The template's YAML, and the period: by default, from the compared statistic's first hour to this hour."""
    template = template or find_template(config_dir, sensor)
    end = end or datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    if start is None:
        statistic_id = compare_with or load_template_sensor(template, sensor).entity_id
        if (start := first_hour(reader, statistic_id, end)) is None:
            raise BacktestError(f"{statistic_id} has no statistics before {end.isoformat()}: give a start")
    return template, start, end
