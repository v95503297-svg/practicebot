"""Тесты выгрузки проверенных копий через rclone."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from appointment_bot.backup_remote import RemoteBackupError, RcloneBackupStorage


def test_rclone_upload_uses_checksum_and_explicit_config(mocker, tmp_path):
    backup_path = tmp_path / "clients-20300101.sqlite3"
    backup_path.write_bytes(b"verified backup")
    config_path = tmp_path / "rclone.conf"
    config_path.write_text("[archive]\ntype = local\n", encoding="utf-8")
    copied_configs = []

    def run_rclone(command, **kwargs):
        temporary_config = command[command.index("--config") + 1]
        copied_configs.append(temporary_config)
        assert temporary_config != str(config_path.resolve())
        assert Path(temporary_config).read_text(encoding="utf-8") == (
            "[archive]\ntype = local\n"
        )
        return SimpleNamespace(returncode=0)

    run = mocker.patch(
        "appointment_bot.backup_remote.subprocess.run",
        side_effect=run_rclone,
    )
    storage = RcloneBackupStorage(
        destination="archive:appointment-bot/backups/",
        config_file=config_path,
        timeout_seconds=120,
        max_attempts=4,
    )

    result = storage.upload(backup_path)

    assert result.local_path == backup_path.resolve()
    assert result.remote_path == (
        "archive:appointment-bot/backups/clients-20300101.sqlite3"
    )
    command = run.call_args.args[0]
    assert command[:4] == [
        "rclone",
        "copyto",
        str(backup_path.resolve()),
        result.remote_path,
    ]
    assert "--checksum" in command
    assert command[command.index("--retries") + 1] == "4"
    assert command[command.index("--config") + 1] == copied_configs[0]
    assert not Path(copied_configs[0]).exists()
    assert run.call_args.kwargs["timeout"] == 120
    assert run.call_args.kwargs["shell"] is False


def test_rclone_upload_reports_command_failure_without_exposing_output(mocker, tmp_path):
    backup_path = tmp_path / "clients.sqlite3"
    backup_path.write_bytes(b"verified backup")
    mocker.patch(
        "appointment_bot.backup_remote.subprocess.run",
        return_value=SimpleNamespace(
            returncode=9,
            stderr="secret-token-must-not-be-in-the-error",
        ),
    )
    storage = RcloneBackupStorage(destination="archive:backups")

    with pytest.raises(RemoteBackupError, match="кодом 9") as error:
        storage.upload(backup_path)

    assert "secret-token" not in str(error.value)


def test_rclone_upload_reports_timeout(mocker, tmp_path):
    backup_path = tmp_path / "clients.sqlite3"
    backup_path.write_bytes(b"verified backup")
    mocker.patch(
        "appointment_bot.backup_remote.subprocess.run",
        side_effect=subprocess.TimeoutExpired("rclone", timeout=10),
    )
    storage = RcloneBackupStorage(
        destination="archive:backups",
        timeout_seconds=10,
    )

    with pytest.raises(RemoteBackupError, match="10 секунд"):
        storage.upload(backup_path)


def test_rclone_upload_requires_existing_config_file(mocker, tmp_path):
    backup_path = tmp_path / "clients.sqlite3"
    backup_path.write_bytes(b"verified backup")
    run = mocker.patch("appointment_bot.backup_remote.subprocess.run")
    storage = RcloneBackupStorage(
        destination="archive:backups",
        config_file=tmp_path / "missing.conf",
    )

    with pytest.raises(RemoteBackupError, match="Конфигурация rclone не найдена"):
        storage.upload(backup_path)

    run.assert_not_called()
