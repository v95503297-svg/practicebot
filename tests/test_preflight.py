import json
import sqlite3
import sys
import pytest
from pathlib import Path
from types import SimpleNamespace

from appointment_bot.preflight import (
    check_required_values,
    check_rclone_access,
    check_rclone_configuration,
    check_service_account_file,
    check_storage_paths,
)


def test_required_values_reject_template_placeholders():
    result = check_required_values({
        "TELEGRAM_TOKEN": "replace_with_botfather_token",
        "CALENDAR_ID": "calendar@example.com",
        "BOT_CONTACT_TG_USERNAME": "",
    })

    assert result.ok is False
    assert "TELEGRAM_TOKEN" in result.message
    assert "BOT_CONTACT_TG_USERNAME" in result.message
    assert "calendar@example.com" not in result.message


@pytest.mark.parametrize("value", [None, "", "   "])
def test_required_values_reject_empty_without_printing_values(value):
    result = check_required_values({"TEST_SETTING": value})
    assert not result.ok
    assert "TEST_SETTING" in result.message


@pytest.mark.parametrize("payload", [[], None, 12, "secret-text", {"type": "service_account",
    "client_email": "", "private_key": [], "token_uri": "https://example.invalid"}])
def test_key_structure_failures_return_safe_check_result(tmp_path, payload):
    path = tmp_path / "key.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = check_service_account_file(path)
    assert not result.ok
    assert "secret-text" not in result.message


def test_service_account_structure_is_checked_without_exposing_key(tmp_path):
    key_path = tmp_path / "service-account.json"
    private_key = "PRIVATE-TEST-VALUE"
    key_path.write_text(
        json.dumps({
            "type": "service_account",
            "client_email": "bot@example.invalid",
            "private_key": private_key,
            "token_uri": "https://oauth2.example.invalid/token",
        }),
        encoding="utf-8",
    )

    result = check_service_account_file(key_path)

    assert result.ok is True
    assert private_key not in result.message


def test_storage_check_validates_existing_sqlite_database(tmp_path):
    database_path = tmp_path / "data" / "clients.db"
    database_path.parent.mkdir()
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE clients (chat_id INTEGER PRIMARY KEY)")

    result = check_storage_paths(database_path, tmp_path / "backups")

    assert result.ok is True
    assert (tmp_path / "backups").is_dir()
    assert not list(tmp_path.rglob(".preflight-*.tmp"))


def test_rclone_configuration_requires_executable_when_enabled(tmp_path):
    result = check_rclone_configuration(
        enabled=True,
        backup_enabled=True,
        destination="gdrive:appointment-bot/backups",
        executable=str(tmp_path / "missing-rclone"),
        config_file=None,
    )

    assert result.ok is False
    assert "rclone не найден" in result.message


def test_rclone_access_uses_temporary_config_and_read_only_command(mocker, tmp_path):
    config_path = tmp_path / "rclone.conf"
    config_path.write_text("[gdrive]\ntype = drive\ntoken = SECRET\n", encoding="utf-8")
    copied_config_paths = []

    def run_rclone(command, **kwargs):
        copied_config = Path(command[command.index("--config") + 1])
        copied_config_paths.append(copied_config)
        assert copied_config != config_path
        assert copied_config.read_text(encoding="utf-8").endswith("token = SECRET\n")
        assert command[1:4] == [
            "lsf",
            "gdrive:appointment-bot/backups",
            "--max-depth",
        ]
        assert kwargs["shell"] is False
        return SimpleNamespace(returncode=0)

    mocker.patch(
        "appointment_bot.preflight.resolve_executable",
        return_value=sys.executable,
    )
    mocker.patch(
        "appointment_bot.preflight.subprocess.run",
        side_effect=run_rclone,
    )

    result = check_rclone_access(
        destination="gdrive:appointment-bot/backups",
        executable="rclone",
        config_file=config_path,
        timeout_seconds=30,
    )

    assert result.ok is True
    assert "SECRET" not in result.message
    assert len(copied_config_paths) == 1
    assert not copied_config_paths[0].exists()
