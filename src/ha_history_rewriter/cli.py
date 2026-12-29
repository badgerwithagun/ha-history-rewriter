"""Command line interface: a thin layer over the package."""

import argparse
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .backup import (
    UnreadableFileError, UnsupportedStatisticError, UnsupportedVersionError, export_statistic, read_backups, restore,
)
from .client import AuthenticationError, HomeAssistantClient, HomeAssistantError, UnknownStatisticError
from .reader import first_hour
from .recorder import RecorderError
from .recorder_database import RecorderDatabase
from .spook_writer import SpookWriter


def _utc_datetime(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _text(name: str) -> str:
    """A file's text, or standard input's for -."""
    if name == "-":
        return sys.stdin.read()
    try:
        return Path(name).read_text()
    except OSError as error:
        raise argparse.ArgumentTypeError(str(error))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ha-history-rewriter")
    parser.add_argument(
        "--url",
        default=os.environ.get("HA_URL", "ws://homeassistant.local:8123/api/websocket"),
        help="Home Assistant WebSocket URL (default: $HA_URL)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    export = commands.add_parser("export", help="Write a backup of a statistic's hourly rows to standard output")
    export.add_argument("--sensor", metavar="ENTITY_ID", required=True, help="The statistic to back up")
    _add_period_arguments(export, "now")
    _add_config_dir_argument(export)
    _add_default_recorder_argument(export, "save the 5-minute rows and recorded states too")

    restore_command = commands.add_parser("restore", help="Import backups back into the recorder")
    restore_command.add_argument(
        "backups", type=_text, nargs="?", default="-", metavar="backup_file",
        help="Backups, as export writes them (default: standard input)",
    )
    restore_command.add_argument("--log-file", type=Path, metavar="FILE", help="Append a JSON line to this file for each backup restored")
    _add_recorder_argument(restore_command, "put back the 5-minute rows and recorded states saved with the backup")

    backtest = commands.add_parser(
        "backtest", help="Replay a template sensor over a past period and compare it with its statistics"
    )
    _add_replay_arguments(backtest)
    backtest.add_argument("--compare-with", metavar="STATISTIC_ID", help="Statistic to compare with (default: the sensor's own)")

    rewrite_command = commands.add_parser(
        "rewrite", help="Replace a period of a template sensor's statistics with its replay (dry run by default)"
    )
    _add_replay_arguments(rewrite_command)
    rewrite_command.add_argument(
        "--utility-meter", dest="utility_meters", metavar="STATISTIC_ID[:CYCLE]", action="append", default=[],
        help="Also rewrite a utility meter of the sensor; CYCLE is hourly, daily, weekly, monthly, quarterly or "
        "yearly (repeatable)",
    )
    rewrite_command.add_argument(
        "--energy-cost", dest="energy_costs", metavar="STATISTIC_ID:PRICE|PRICE_SENSOR", action="append", default=[],
        help="Also rewrite the Energy dashboard's cost sum of the sensor, at a fixed price per unit or each hour's mean of a price sensor (repeatable)",
    )
    _add_default_recorder_argument(
        rewrite_command, "write the replay's 5-minute rows and recorded states too, and run to now"
    )
    _add_write_arguments(rewrite_command)

    remap_command = commands.add_parser(
        "remap", help="Map a statistic's rows through a table of old to new values, with its sums (dry run by default)"
    )
    remap_command.add_argument(
        "--table", type=_text, metavar="FILE", required=True,
        help="CSV of old,new values, joined by straight lines; - for standard input",
    )
    remap_command.add_argument(
        "--sensor", metavar="ENTITY_ID", required=True, help="The measurement to map: its mean, min and max"
    )
    _add_period_arguments(
        remap_command,
        "the start of the last hour ended 15 minutes ago, or now with the recorder's database",
    )
    remap_command.add_argument(
        "--sum", dest="sums", metavar="STATISTIC_ID", action="append", default=[],
        help="A total that counts the statistic's changes, such as the amount used or its cost: each hour's change is "
        "scaled by the table's slope across that hour (repeatable)",
    )
    _add_config_dir_argument(remap_command)
    _add_default_recorder_argument(remap_command, "convert the 5-minute rows and recorded states too, and run to now")
    _add_write_arguments(remap_command)

    undo_command = commands.add_parser(
        "undo", help="Undo a rewrite or remap: restore the rows it overwrote and delete the hours it added"
    )
    undo_command.add_argument(
        "backups", type=_text, nargs="*", metavar="backup_file",
        help="The backup file a run wrote, with --backup (default: standard input)",
    )
    undo_command.add_argument("--log-file", type=Path, metavar="FILE", required=True, help="The log file the run wrote to")
    _add_recorder_argument(undo_command, "put back the 5-minute rows and recorded states a run wrote")
    return parser


def _add_write_arguments(command: argparse.ArgumentParser):
    command.add_argument("--write", action="store_true", help="Back up, then write: without it, a dry run")
    command.add_argument(
        "--backup", type=Path, metavar="FILE",
        help="New file for the backups of every statistic written, for undo; needed with --write",
    )
    command.add_argument(
        "--log-file", type=Path, metavar="FILE",
        help="File to append a JSON line to for each step written, for undo; needed with --write",
    )


def _add_recorder_argument(command: argparse.ArgumentParser, purpose: str):
    command.add_argument(
        "--recorder-db", type=Path, metavar="PATH",
        help=f"The recorder's SQLite database, home-assistant_v2.db, to {purpose}",
    )


def _add_config_dir_argument(command: argparse.ArgumentParser):
    command.add_argument(
        "--config-dir", type=Path, metavar="PATH", default=Path(os.environ.get("HA_CONFIG_DIR", "/config")),
        help="Home Assistant's config folder, where a sensor's definition and the recorder's database are found "
        "(default: $HA_CONFIG_DIR or /config)",
    )


def _add_default_recorder_argument(command: argparse.ArgumentParser, purpose: str):
    command.add_argument(
        "--recorder-db", type=Path, metavar="PATH",
        help=f"The recorder's SQLite database, to {purpose} (default: home-assistant_v2.db in --config-dir, if there is one)",
    )


def _default_recorder(arguments: argparse.Namespace, access_token: str):
    """The recorder's database in the config folder, unless another is given."""
    if arguments.recorder_db is not None:
        return
    default = arguments.config_dir / "home-assistant_v2.db"
    if not default.is_file():
        _log(f"No recorder database at {arguments.config_dir}: hourly rows only, without --recorder-db")
        return
    with HomeAssistantClient.connect(arguments.url, access_token) as client:
        if client.recorder_is_in_config_folder():
            arguments.recorder_db = default
        else:
            _log(f"The recorder uses another database than {default}: hourly rows only, without --recorder-db")


def _add_period_arguments(command: argparse.ArgumentParser, default_end: str):
    command.add_argument(
        "--start", type=_utc_datetime, metavar="TIME",
        help="ISO-8601, UTC if no offset (default: the statistic's first hour)",
    )
    command.add_argument(
        "--end", type=_utc_datetime, metavar="TIME", help=f"ISO-8601, UTC if no offset, exclusive (default: {default_end})"
    )


def _add_replay_arguments(command: argparse.ArgumentParser):
    command.add_argument(
        "--sensor", metavar="ENTITY_ID",
        help="The sensor to replay; without --template, its definition is read from --config-dir",
    )
    command.add_argument(
        "--template", type=_text, metavar="FILE",
        help="YAML as under template: in configuration.yaml, in place of the sensor's own; - for standard input",
    )
    _add_config_dir_argument(command)
    _add_period_arguments(command, "the start of this hour, or now for a rewrite with the recorder's database")
    command.add_argument(
        "--settings", type=_text, action="append", default=[], metavar="FILE",
        help="YAML of entity ID: state, or a list of them with optional from and until (repeatable)",
    )
    command.add_argument(
        "--set", dest="overrides", metavar="ENTITY_ID=STATE", action="append", default=[],
        help="Hold an entity at a state for the whole period; overrides --settings (repeatable)",
    )
    command.add_argument(
        "--format", choices=("json", "csv", "html"), default="json",
        help="Standard output: the summary as JSON, old and new for each hour as CSV, or an HTML chart (default: json)",
    )
    command.add_argument(
        "--statistics-only", action="store_true",
        help="Replay hourly statistics even where inputs' recorded states are kept (about the last 7 days)",
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    arguments = parser.parse_args(argv)
    if arguments.command in ("backtest", "rewrite") and not (arguments.sensor or arguments.template):
        parser.error("give --sensor, --template or both")
    if getattr(arguments, "write", False):
        if arguments.backup is None or arguments.log_file is None:
            parser.error("--write needs --backup and --log-file")
        if arguments.backup.exists():
            parser.error(f"--backup {arguments.backup} exists: give a new file")
    access_token = os.environ.get("HA_TOKEN")
    if not access_token:
        print("Set HA_TOKEN to a long-lived access token.", file=sys.stderr)
        return 2
    try:
        if arguments.command in ("export", "rewrite", "remap"):
            _default_recorder(arguments, access_token)
        if arguments.command == "remap" and arguments.write and arguments.end is None and arguments.recorder_db:
            _wait_for_write_window()
        return _run(arguments, access_token)
    except (
        AuthenticationError, HomeAssistantError, UnknownStatisticError, UnsupportedStatisticError,
        UnsupportedVersionError, UnreadableFileError, RecorderError,
    ) as error:
        print(error, file=sys.stderr)
        return 1


def _run(arguments: argparse.Namespace, access_token: str) -> int:
    with HomeAssistantClient.connect(arguments.url, access_token) as client:
        if arguments.command == "backtest":
            return _backtest(client, arguments)
        if arguments.command == "rewrite":
            return _rewrite(client, arguments)
        if arguments.command == "undo":
            return _undo(client, arguments)
        if arguments.command == "remap":
            return _remap(client, arguments)
        if arguments.command == "export":
            end = arguments.end or datetime.now(timezone.utc)
            start = arguments.start or first_hour(client, arguments.sensor, end)
            if start is None:
                raise UnknownStatisticError(f"{arguments.sensor} has no statistics before {end.isoformat()}: give --start")
            recorder = RecorderDatabase(arguments.recorder_db) if arguments.recorder_db else None
            print(json.dumps(export_statistic(client, arguments.sensor, start, end, recorder)))
        elif arguments.command == "restore":
            writer = SpookWriter(client, arguments.recorder_db)
            for backup in read_backups(arguments.backups):
                log_entry = restore(writer, backup, arguments.log_file)
                print(f"Restored {backup['statistic_id']} from {backup['period_start']} to {backup['period_end']}",
                      file=sys.stderr)
                if "name_changed" in log_entry:
                    print(
                        f"Warning: Spook set the statistic name to {log_entry['name_changed']['to']!r} (was null)",
                        file=sys.stderr,
                    )
    return 0


@contextmanager
def _backup_file(path: Path | None):
    """Opened only for a write; removed if the run fails before backing anything up, so it can be run again."""
    if path is None:
        yield None
        return
    stream = path.open("x")
    try:
        yield stream
    finally:
        stream.close()
        if path.stat().st_size == 0:
            path.unlink()


class _UsageError(Exception):
    pass


def _settings(arguments: argparse.Namespace) -> list:
    from .backtest import SettingsSection, load_settings

    overrides = {}
    for override in arguments.overrides:
        entity_id, separator, state = override.partition("=")
        if not separator:
            raise _UsageError(f"--set takes ENTITY_ID=STATE, not {override!r}")
        overrides[entity_id.strip()] = state.strip()
    settings = [section for settings_text in arguments.settings for section in load_settings(settings_text)]
    return settings + [SettingsSection(overrides)]


def _replay_inputs(client: HomeAssistantClient, arguments: argparse.Namespace, compare_with: str | None = None):
    """A rewrite with the recorder's database and no --end runs on to now, as rewrite() decides."""
    from .replay_inputs import replay_inputs

    return replay_inputs(
        client, arguments.config_dir, arguments.sensor, arguments.template, arguments.start, arguments.end, compare_with
    )


def _backtest(client: HomeAssistantClient, arguments: argparse.Namespace) -> int:
    # Imported here: rendering needs the homeassistant package, which export and restore don't
    from .backtest import BacktestError, backtest

    try:
        template, start, end = _replay_inputs(client, arguments, arguments.compare_with)
        result = backtest(
            client, template, start, end,
            settings=_settings(arguments), compare_with=arguments.compare_with,
            sensor=arguments.sensor, statistics_only=arguments.statistics_only,
        )
    except _UsageError as error:
        print(error, file=sys.stderr)
        return 2
    except BacktestError as error:
        print(error, file=sys.stderr)
        return 1
    _print_report(result, arguments.format)
    return 0


def _print_report(result, report_format: str) -> None:
    for warning in result.summary["warnings"]:
        print(f"Warning: {warning}", file=sys.stderr)
    if report_format == "csv":
        result.write_csv(sys.stdout)
    elif report_format == "html":
        sys.stdout.write(result.html_report())
    else:
        print(json.dumps(result.summary, indent=2))


def _rewrite(client: HomeAssistantClient, arguments: argparse.Namespace) -> int:
    from .backtest import BacktestError
    from .command_line_runs import rewrite
    from .rewrite import EnergyCost, RewriteError, UtilityMeter

    try:
        derived = [
            UtilityMeter(statistic_id, cycle or None)
            for statistic_id, _, cycle in (option.partition(":") for option in arguments.utility_meters)
        ] + [_energy_cost(option, EnergyCost) for option in arguments.energy_costs]
    except (_UsageError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    try:
        to_now = arguments.end is None and arguments.recorder_db is not None
        template, start, end = _replay_inputs(client, arguments)
        with _backup_file(arguments.backup if arguments.write else None) as backup:
            result = rewrite(
                client, template, start, None if to_now else end,
                backup=backup, log_file=arguments.log_file, write=arguments.write,
                settings=_settings(arguments), sensor=arguments.sensor, statistics_only=arguments.statistics_only,
                derived=derived, recorder=arguments.recorder_db,
            )
    except _UsageError as error:
        print(error, file=sys.stderr)
        return 2
    except (BacktestError, RewriteError, RecorderError) as error:
        print(error, file=sys.stderr)
        return 1
    _print_report(result.backtest, arguments.format)
    if to_now and result.backtest.states_end:
        _log(f"Hourly rows to {result.period_end.isoformat()}; 5-minute rows and states to "
             f"{result.backtest.states_end.isoformat()}")
    elif result.period_end < end:
        _log(f"The period ends at {result.period_end.isoformat()}: later hours may still be being compiled")
    for statistic_write in [result, *result.derived]:
        _log(
            f"{statistic_write.statistic_id}: {len(statistic_write.overwritten_hours)} hours overwritten, "
            f"{len(statistic_write.new_hours)} new, {len(statistic_write.cleared_hours)} hours with rows cleared, "
            "as the replay leaves them blank"
            + (f", later sums shifted by {statistic_write.sum_adjustment:g}" if statistic_write.sum_adjustment else "")
        )
        if arguments.recorder_db and statistic_write is result:
            _log(f"{statistic_write.statistic_id}: {statistic_write.five_minute_rows} 5-minute rows and "
                 f"{statistic_write.states} recorded states restated in the recorder's database")
        if statistic_write.backup_id:
            _log(f"Backed up {statistic_write.statistic_id} to {arguments.backup}")
        if statistic_write.recorder_seconds is not None:
            _log(f"The recorder's database was locked for {statistic_write.recorder_seconds:.2f} s")
        for refusal in statistic_write.refusals:
            _log(f"--write would refuse: {refusal}")
    if not arguments.write:
        _log(DRY_RUN)
    return 0


DRY_RUN = "Dry run: nothing written. Run with --write --backup FILE --log-file FILE to back up and write."


def _log(message: str):
    print(message, file=sys.stderr)


def _energy_cost(option: str, energy_cost_type):
    statistic_id, _, price = option.rpartition(":")
    if not statistic_id:
        raise _UsageError(f"--energy-cost takes STATISTIC_ID:PRICE or STATISTIC_ID:PRICE_SENSOR, not {option!r}")
    try:
        return energy_cost_type(statistic_id, price=float(price))
    except ValueError:
        if "." not in price:
            raise _UsageError(f"--energy-cost takes STATISTIC_ID:PRICE or STATISTIC_ID:PRICE_SENSOR, not {option!r}")
        return energy_cost_type(statistic_id, price_entity=price)


def _undo(client: HomeAssistantClient, arguments: argparse.Namespace) -> int:
    from .rewrite import RewriteError, undo

    writer = SpookWriter(client, arguments.recorder_db)
    for backup in [backup for text in arguments.backups or [sys.stdin.read()] for backup in read_backups(text)]:
        try:
            log_entry = undo(writer, backup, arguments.log_file)
        except (RewriteError, RecorderError) as error:
            print(error, file=sys.stderr)
            return 1
        _log(
            f"Undid the rewrite of {log_entry['statistic_id']}: restored {log_entry['period_start']} to "
            f"{log_entry['period_end']} from its {log_entry['restored_row_count']} backed-up rows"
        )
    return 0


def _wait_for_write_window():
    """Before connecting, as Home Assistant may close a connection left idle while waiting."""
    import time

    from .spook_writer import seconds_until_write_window

    if wait := seconds_until_write_window(datetime.now(timezone.utc)):
        until = datetime.fromtimestamp(time.time() + wait, timezone.utc)
        _log(f"Waiting until {until:%H:%M:%S} UTC, after the recorder's next 5-minute compile")
        time.sleep(wait)


def _remap(client: HomeAssistantClient, arguments: argparse.Namespace) -> int:
    from .command_line_runs import remap
    from .remap import RemapError
    from .rewrite import RewriteError, last_settled_hour

    try:
        now = datetime.now(timezone.utc)
        end = arguments.end
        if end is None and arguments.recorder_db is None:
            end = last_settled_hour(now)
        start = arguments.start or first_hour(client, arguments.sensor, end or now)
        if start is None:
            raise RemapError(f"{arguments.sensor} has no statistics: give --start")
        with _backup_file(arguments.backup if arguments.write else None) as backup:
            result = remap(
                client, arguments.table, arguments.sensor, start, end,
                sums=arguments.sums, recorder=arguments.recorder_db, write=arguments.write,
                backup=backup, log_file=arguments.log_file,
            )
    except (RewriteError, RecorderError) as error:
        print(error, file=sys.stderr)
        return 1
    print(f"Hourly rows to {result.hourly_end.isoformat()}; 5-minute rows and states to {result.cutoff.isoformat()}")
    for statistic_write in result.writes:
        print(
            f"{statistic_write.statistic_id}: {statistic_write.hours} hours, {statistic_write.five_minute_rows} "
            f"5-minute rows, {statistic_write.states} states"
            + (f", sum changed by {statistic_write.sum_change:+g}" if statistic_write.sum_change is not None else "")
            + (f"; {statistic_write.outside_table} values outside the table, held at its ends"
               if statistic_write.outside_table else "")
        )
        if statistic_write.backup_id:
            _log(f"Backed up {statistic_write.statistic_id} to {arguments.backup}")
    if result.recorder_seconds is not None:
        _log(f"The recorder's database was locked for {result.recorder_seconds:.2f} s")
    if not arguments.write:
        _log(DRY_RUN)
    return 0


if __name__ == "__main__":
    sys.exit(main())
