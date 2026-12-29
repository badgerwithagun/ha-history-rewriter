import json
from datetime import datetime, timezone

import pytest

from fake_home_assistant import FakeHomeAssistant
from ha_history_rewriter.backup import backup_id
from ha_history_rewriter.spook_writer import SpookWriter
from ha_history_rewriter import (
    AuthenticationError,
    HomeAssistantClient,
    HomeAssistantError,
    export_statistic,
    restore,
    UnknownStatisticError,
    UnsupportedStatisticError,
    UnsupportedVersionError,
)

DISTANCE = {
    "statistic_id": "sensor.distance",
    "source": "recorder",
    "name": None,
    "unit_of_measurement": "m",
    "mean_type": 1,
    "has_sum": False,
}

METER = {
    "statistic_id": "sensor.meter",
    "source": "recorder",
    "name": None,
    "unit_of_measurement": "kWh",
    "mean_type": 0,
    "has_sum": True,
}


WIND_DIRECTION = {
    "statistic_id": "sensor.wind_direction",
    "source": "recorder",
    "name": None,
    "unit_of_measurement": "°",
    "mean_type": 2,
    "has_sum": False,
}


def utc(*arguments):
    return datetime(*arguments, tzinfo=timezone.utc)


@pytest.fixture
def home_assistant():
    with FakeHomeAssistant() as fake:
        fake.add_statistic(
            METER,
            [
                {"start": "2026-11-27T09:00:00+00:00", "state": 0.5, "sum": 0.5, "last_reset": None},
                {"start": "2026-11-27T10:00:00+00:00", "state": 1.25, "sum": 1.25, "last_reset": None},
                {"start": "2026-11-27T11:00:00+00:00", "state": 2.0, "sum": 2.0, "last_reset": None},
            ],
        )
        fake.add_statistic(
            DISTANCE,
            [
                {"start": "2026-11-27T09:00:00+00:00", "mean": 0.512, "min": 0.508, "max": 0.515},
                {"start": "2026-11-27T10:00:00+00:00", "mean": 0.514, "min": 0.511, "max": 0.519},
            ],
        )
        fake.add_statistic(
            WIND_DIRECTION,
            [{"start": "2026-11-27T09:00:00+00:00", "mean": 350.0, "min": 10.0, "max": 340.0}],
        )
        yield fake


def test_export_writes_metadata_and_hourly_rows_ready_for_import(home_assistant, tmp_path):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.meter", utc(2026, 11, 27, 9), utc(2026, 11, 27, 11)
        )

    assert backup["statistic_id"] == "sensor.meter"
    assert backup["ha_version"] == "2026.12.1"
    assert backup["period_start"] == "2026-11-27T09:00:00+00:00"
    assert backup["period_end"] == "2026-11-27T11:00:00+00:00"
    assert backup["metadata"] == METER | {"unit_class": None}
    assert backup["rows"] == [
        {"start": "2026-11-27T09:00:00+00:00", "mean": None, "min": None, "max": None,
         "state": 0.5, "sum": 0.5, "last_reset": None},
        {"start": "2026-11-27T10:00:00+00:00", "mean": None, "min": None, "max": None,
         "state": 1.25, "sum": 1.25, "last_reset": None},
    ]


def without_exported_at_and_name(backup):
    """Spook replaces a null name with the statistic ID, so a restore can't keep it."""
    backup = json.loads(json.dumps(backup))
    del backup["exported_at"]
    del backup["metadata"]["name"]
    return backup


@pytest.mark.parametrize("statistic_id", ["sensor.meter", "sensor.distance"])
def test_restore_puts_back_the_exported_rows_after_they_were_rewritten(home_assistant, tmp_path, statistic_id):
    period_start, period_end = utc(2026, 11, 27, 9), utc(2026, 11, 27, 11)
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        original_backup = export_statistic(client, statistic_id, period_start, period_end)
        home_assistant.add_statistic(
            home_assistant.metadata[statistic_id],
            [{"start": "2026-11-27T10:00:00+00:00", "mean": 9.9, "min": 9.9, "max": 9.9, "state": 9.9, "sum": 9.9}],
        )

        restore(SpookWriter(client), original_backup, tmp_path / "rewrites.jsonl")

        backup_after_restore = export_statistic(client, statistic_id, period_start, period_end)
    assert without_exported_at_and_name(backup_after_restore) == without_exported_at_and_name(original_backup)


def test_each_restore_appends_a_log_entry_naming_the_backup(home_assistant, tmp_path):
    log_file = tmp_path / "rewrites.jsonl"
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.meter", utc(2026, 11, 27, 9), utc(2026, 11, 27, 12)
        )
        restore(SpookWriter(client), backup, log_file)
        restore(SpookWriter(client), backup, log_file)

    entries = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert len(entries) == 2
    assert {key: value for key, value in entries[0].items() if key != "time"} == {
        "action": "restore",
        "statistic_id": "sensor.meter",
        "period_start": "2026-11-27T09:00:00+00:00",
        "period_end": "2026-11-27T12:00:00+00:00",
        "row_count": 3,
        "backup": backup_id(backup),
        "name_changed": {"from": None, "to": "sensor.meter"},
    }
    assert datetime.fromisoformat(entries[0]["time"]).tzinfo is not None


def test_restore_records_that_spook_replaces_a_null_name_with_the_statistic_id(home_assistant, tmp_path):
    log_file = tmp_path / "rewrites.jsonl"
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.meter", utc(2026, 11, 27, 9), utc(2026, 11, 27, 12)
        )
        returned_entry = restore(SpookWriter(client), backup, log_file)

    logged_entry = json.loads(log_file.read_text())
    assert logged_entry == returned_entry
    assert logged_entry["name_changed"] == {"from": None, "to": "sensor.meter"}
    assert home_assistant.metadata["sensor.meter"]["name"] == "sensor.meter"


def test_rejected_import_raises_home_assistant_error_and_is_not_logged(home_assistant, tmp_path):
    log_file = tmp_path / "rewrites.jsonl"
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.meter", utc(2026, 11, 27, 9), utc(2026, 11, 27, 12)
        )
        home_assistant.fail_service_calls("home_assistant_error", "Recorder is not running")

        with pytest.raises(HomeAssistantError, match="Recorder is not running") as error:
            restore(SpookWriter(client), backup, log_file)

    assert error.value.code == "home_assistant_error"
    assert not log_file.exists()


def test_invalid_access_token_is_refused_at_connect(home_assistant):
    with pytest.raises(AuthenticationError, match="Invalid access token"):
        with HomeAssistantClient.connect(home_assistant.url, "wrong-token"):
            pass


def test_restore_refuses_a_circular_mean_because_spook_would_import_it_as_arithmetic(home_assistant, tmp_path):
    log_file = tmp_path / "rewrites.jsonl"
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.wind_direction", utc(2026, 11, 27, 9), utc(2026, 11, 27, 10)
        )

        with pytest.raises(UnsupportedStatisticError, match="circular mean"):
            restore(SpookWriter(client), backup, log_file)

    assert home_assistant.metadata["sensor.wind_direction"]["mean_type"] == 2
    assert not log_file.exists()


def test_restore_of_a_deleted_statistic_is_refused_as_only_the_integration_adds_one(home_assistant, tmp_path):
    log_file = tmp_path / "rewrites.jsonl"
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(client, "sensor.meter", utc(2026, 11, 27, 9), utc(2026, 11, 27, 11))
        del home_assistant.metadata["sensor.meter"]

        with pytest.raises(UnsupportedStatisticError, match="integration's restore action"):
            restore(SpookWriter(client), backup, log_file)

    assert "sensor.meter" not in home_assistant.metadata
    assert not log_file.exists()


def test_export_of_an_unknown_statistic_raises_a_clear_error(home_assistant, tmp_path):
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        with pytest.raises(UnknownStatisticError, match="No statistics found for sensor.does_not_exist"):
            export_statistic(client, "sensor.does_not_exist", utc(2026, 12, 1), utc(2026, 12, 2))



def test_export_holds_values_in_the_statistics_unit_when_the_display_unit_differs(home_assistant, tmp_path):
    home_assistant.add_statistic(
        {"statistic_id": "sensor.energy_used", "source": "recorder", "name": None,
         "unit_of_measurement": "kWh", "mean_type": 0, "has_sum": True},
        [{"start": "2026-11-27T09:00:00+00:00", "state": 1.5, "sum": 1.5}],
        unit_class="energy",
        display_unit_of_measurement="Wh",
    )
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(
            client, "sensor.energy_used", utc(2026, 11, 27, 9), utc(2026, 11, 27, 10)
        )

    assert backup["metadata"]["unit_of_measurement"] == "kWh"
    assert [(row["state"], row["sum"]) for row in backup["rows"]] == [(1.5, 1.5)]


def test_restore_reproduces_the_backup_exactly_removing_rows_added_since(home_assistant, tmp_path):
    statistic_id = "sensor.distance"
    with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
        backup = export_statistic(client, statistic_id, utc(2026, 11, 27, 9), utc(2026, 11, 27, 12))
        home_assistant.add_statistic(
            home_assistant.metadata[statistic_id],
            [{"start": "2026-11-27T11:00:00+00:00", "mean": 0.6, "min": 0.6, "max": 0.6}],
        )

        restore(SpookWriter(client), backup, tmp_path / "rewrites.jsonl")

    assert sorted(home_assistant.statistics[statistic_id]) == [
        datetime(2026, 11, 27, 9, tzinfo=timezone.utc).timestamp() * 1000,
        datetime(2026, 11, 27, 10, tzinfo=timezone.utc).timestamp() * 1000,
    ]


def test_restore_refuses_where_home_assistant_could_only_clear_the_whole_statistic(tmp_path):
    with FakeHomeAssistant(ha_version="2026.11.3") as home_assistant:
        home_assistant.add_statistic(DISTANCE, [])
        with HomeAssistantClient.connect(home_assistant.url, "valid-token") as client:
            backup = export_statistic(
                client, "sensor.distance", utc(2026, 11, 27, 9), utc(2026, 11, 27, 12)
            )

            with pytest.raises(UnsupportedVersionError, match="2026.12"):
                restore(SpookWriter(client), backup, tmp_path / "rewrites.jsonl")
