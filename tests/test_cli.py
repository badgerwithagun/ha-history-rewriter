"""The command line: data on standard output, messages on standard error, files only where given."""

import io
import json
import sys

import pytest

from fake_home_assistant import FakeHomeAssistant
from recorder_tables import make_recorder
from ha_history_rewriter.cli import main
from test_backtest import hourly, measurement
from test_config_folder import write_config
from test_rewrite import MILLIMETRES_TEMPLATE, stored_means

PERIOD = ["--start", "2026-11-27T09:00", "--end", "2026-11-27T12:00"]


@pytest.fixture
def millimetres(home_assistant, monkeypatch):
    monkeypatch.setenv("HA_TOKEN", "valid-token")
    home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
    home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, 513.0, 519.0))
    return home_assistant


def run(home_assistant, monkeypatch, *arguments, stdin=""):
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return main(["--url", home_assistant.url, *arguments])


def test_export_writes_to_stdout_and_restore_reads_stdin(millimetres, monkeypatch, tmp_path, capsys):
    assert run(millimetres, monkeypatch, "export", "--sensor", "sensor.distance_millimetres",
               "--config-dir", str(tmp_path)) == 0
    backup = capsys.readouterr().out
    millimetres.add_statistic(
        millimetres.metadata["sensor.distance_millimetres"],
        [{"start": "2026-11-27T10:00:00+00:00", "mean": 9.9, "min": 9.9, "max": 9.9}],
    )

    assert run(millimetres, monkeypatch, "restore", stdin=backup) == 0

    assert stored_means(millimetres, "sensor.distance_millimetres") == {9: 511.0, 10: 513.0, 11: 519.0}
    assert "Restored sensor.distance_millimetres" in capsys.readouterr().err


def test_a_backup_with_its_entity_id_changed_gives_another_sensor_the_history(millimetres, monkeypatch, tmp_path, capsys):
    new_sensors_first_hour = "2026-11-27T11:00"
    millimetres.add_statistic(measurement("sensor.new", "mm"), hourly(None, None, 700.0))
    assert run(millimetres, monkeypatch, "export", "--sensor", "sensor.distance_millimetres",
               "--end", new_sensors_first_hour, "--config-dir", str(tmp_path)) == 0
    backup = capsys.readouterr().out.replace('"sensor.distance_millimetres"', '"sensor.new"')

    assert run(millimetres, monkeypatch, "restore", stdin=backup) == 0

    assert stored_means(millimetres, "sensor.new") == {9: 511.0, 10: 513.0, 11: 700.0}
    assert stored_means(millimetres, "sensor.distance_millimetres") == {9: 511.0, 10: 513.0, 11: 519.0}


def test_rewrite_reads_the_template_from_stdin_and_writes_the_report_to_stdout(millimetres, monkeypatch, capsys):
    assert run(millimetres, monkeypatch, "rewrite", "--template", "-", *PERIOD, "--format", "csv", stdin=MILLIMETRES_TEMPLATE) == 0
    output = capsys.readouterr()
    assert output.out.splitlines()[0].startswith("start,old_mean,old_min,old_max,new_mean")
    assert len(output.out.splitlines()) == 4
    assert "Dry run" in output.err


@pytest.mark.parametrize("options", [["--write"], ["--write", "--backup", "backup.jsonl"], ["--write", "--log-file", "log"]])
def test_a_write_needs_a_backup_and_a_log_file(millimetres, monkeypatch, tmp_path, options):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exit:
        run(millimetres, monkeypatch, "rewrite", "--template", "-", *PERIOD, *options, stdin=MILLIMETRES_TEMPLATE)
    assert exit.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_a_write_refuses_to_overwrite_a_backup(millimetres, monkeypatch, tmp_path):
    (tmp_path / "backup.jsonl").write_text("kept")
    with pytest.raises(SystemExit):
        run(millimetres, monkeypatch, "rewrite", "--template", "-", *PERIOD, "--write", "--backup", str(tmp_path / "backup.jsonl"),
            "--log-file", str(tmp_path / "log"), stdin=MILLIMETRES_TEMPLATE)
    assert (tmp_path / "backup.jsonl").read_text() == "kept"


def test_undo_reads_the_backup_a_write_made_from_stdin(millimetres, monkeypatch, tmp_path):
    backup, log = tmp_path / "backup.jsonl", tmp_path / "log"
    assert run(millimetres, monkeypatch, "rewrite", "--template", "-", *PERIOD, "--write", "--backup", str(backup),
               "--log-file", str(log), stdin=MILLIMETRES_TEMPLATE) == 0
    assert stored_means(millimetres, "sensor.distance_millimetres") == {9: 512.0, 10: 514.0, 11: 520.0}

    assert run(millimetres, monkeypatch, "undo", "--log-file", str(log), stdin=backup.read_text()) == 0

    assert stored_means(millimetres, "sensor.distance_millimetres") == {9: 511.0, 10: 513.0, 11: 519.0}


def test_a_write_refused_before_backing_up_leaves_no_backup_file(monkeypatch, tmp_path):
    monkeypatch.setenv("HA_TOKEN", "valid-token")
    with FakeHomeAssistant(ha_version="2026.11.3") as home_assistant:
        home_assistant.add_statistic(measurement("sensor.distance", "m"), hourly(0.512, 0.514, 0.520))
        home_assistant.add_statistic(measurement("sensor.distance_millimetres", "mm"), hourly(511.0, 513.0, 519.0))
        assert run(home_assistant, monkeypatch, "rewrite", "--template", "-", *PERIOD, "--write",
                   "--backup", str(tmp_path / "backup.jsonl"), "--log-file", str(tmp_path / "log"),
                   stdin=MILLIMETRES_TEMPLATE) == 1
    assert not (tmp_path / "backup.jsonl").exists()


def test_rewrite_finds_the_sensors_definition_and_period_from_the_sensor_alone(millimetres, monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    write_config(config_dir, packages={"distance.yaml": MILLIMETRES_TEMPLATE})
    backup, log = tmp_path / "backup.jsonl", tmp_path / "log"

    assert run(millimetres, monkeypatch, "rewrite", "--sensor", "sensor.distance_millimetres",
               "--config-dir", str(config_dir), "--write", "--backup", str(backup), "--log-file", str(log)) == 0

    assert stored_means(millimetres, "sensor.distance_millimetres") == {9: 512.0, 10: 514.0, 11: 520.0}
    [entry] = [json.loads(line) for line in log.read_text().splitlines()]
    assert entry["period_start"] == "2026-11-27T09:00:00+00:00"


def test_backtest_or_rewrite_needs_a_sensor_or_a_template(millimetres, monkeypatch):
    with pytest.raises(SystemExit) as exit:
        run(millimetres, monkeypatch, "backtest", *PERIOD)
    assert exit.value.code == 2


def test_rewrite_runs_to_now_with_the_recorder_database_in_the_config_folder(millimetres, monkeypatch, tmp_path, capsys):
    config_dir = tmp_path / "config"
    write_config(config_dir, packages={"distance.yaml": MILLIMETRES_TEMPLATE})
    sensor = ["rewrite", "--sensor", "sensor.distance_millimetres", "--config-dir", str(config_dir)]
    assert run(millimetres, monkeypatch, *sensor) == 0
    assert "No recorder database" in capsys.readouterr().err

    millimetres.add_history("sensor.distance", [("2026-11-27T08:50:00+00:00", "0.5")])
    make_recorder(config_dir / "home-assistant_v2.db", [("sensor.distance_millimetres", 0.0, "1")], [])
    assert run(millimetres, monkeypatch, *sensor) == 0
    assert "5-minute rows and states to" in capsys.readouterr().err


def test_a_database_left_in_the_config_folder_is_ignored_once_the_recorder_uses_another(
    millimetres, monkeypatch, tmp_path, capsys
):
    config_dir = tmp_path / "config"
    write_config(config_dir, packages={"distance.yaml": MILLIMETRES_TEMPLATE})
    left = make_recorder(config_dir / "home-assistant_v2.db", [("sensor.distance_millimetres", 0.0, "1")], [])
    before = left.read_bytes()
    millimetres.recorder_in_default_location = False

    assert run(millimetres, monkeypatch, "rewrite", "--sensor", "sensor.distance_millimetres", "--config-dir",
               str(config_dir), "--write", "--backup", str(tmp_path / "backup"), "--log-file", str(tmp_path / "log")) == 0

    assert stored_means(millimetres, "sensor.distance_millimetres") == {9: 512.0, 10: 514.0, 11: 520.0}
    assert left.read_bytes() == before
    assert "The recorder uses another database" in capsys.readouterr().err


def test_remap_reads_the_table_from_stdin_and_takes_the_period_from_the_statistic(
    home_assistant, monkeypatch, tmp_path, capsys
):
    from test_remap import DOUBLE, LEVEL, USED

    monkeypatch.setenv("HA_TOKEN", "valid-token")
    home_assistant.add_statistic(LEVEL, [
        {"start": "2026-11-27T09:00:00+00:00", "mean": 90.0, "min": 80.0, "max": 100.0},
        {"start": "2026-11-27T10:00:00+00:00", "mean": 70.0, "min": 60.0, "max": 80.0},
    ])
    home_assistant.add_statistic(USED, [
        {"start": "2026-11-27T09:00:00+00:00", "state": 20.0, "sum": 20.0},
        {"start": "2026-11-27T10:00:00+00:00", "state": 40.0, "sum": 40.0},
    ])

    assert run(home_assistant, monkeypatch, "remap", "--table", "-", "--sensor", "sensor.level",
               "--sum", "sensor.used", "--config-dir", str(tmp_path), stdin=DOUBLE) == 0

    output = capsys.readouterr()
    assert output.out.splitlines()[1:] == [
        "sensor.level: 2 hours, 0 5-minute rows, 0 states", "sensor.used: 2 hours, 0 5-minute rows, 0 states, sum changed by +20",
    ]
    assert "No recorder database" in output.err and "Dry run" in output.err
