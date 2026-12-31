"""Предварительная проверка устройства перед запуском бота."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    message: str


def _ok(name: str, message: str) -> CheckResult:
    return CheckResult(name=name, ok=True, message=message)


def _failed(name: str, message: str) -> CheckResult:
    return CheckResult(name=name, ok=False, message=message)


def check_required_values(values: Mapping[str, object]) -> CheckResult:
    """Отклоняет незаполненные значения из шаблона, не печатая их содержимое."""
    placeholder_prefixes = ("replace_with_", "change_me", "example_")
    invalid_fields = []
    for field_name, value in values.items():
        normalized = "" if value is None else str(value).strip()
        if not normalized or normalized.lower().startswith(placeholder_prefixes):
            invalid_fields.append(field_name)

    if invalid_fields:
        return _failed(
            "Обязательные настройки",
            "заполните поля: " + ", ".join(sorted(invalid_fields)),
        )
    return _ok("Обязательные настройки", "заполнены")


def check_service_account_file(path: Path) -> CheckResult:
    """Проверяет структуру JSON-ключа без вывода его содержимого."""
    key_path = Path(path)
    if not key_path.is_file():
        return _failed("Google service account", "JSON-ключ не найден")

    try:
        payload = json.loads(key_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return _failed("Google service account", "JSON-ключ не удалось прочитать")

    required_fields = {"type", "client_email", "private_key", "token_uri"}
    if not isinstance(payload, dict) or payload.get("type") != "service_account":
        return _failed("Google service account", "неверный тип ключа")
    if required_fields - payload.keys():
        return _failed("Google service account", "в JSON-ключе отсутствуют обязательные поля")
    if any(not isinstance(payload[name], str) or not payload[name].strip()
           for name in required_fields):
        return _failed("Google service account", "обязательные поля JSON-ключа должны быть заполнены")
    return _ok("Google service account", "структура ключа корректна")


def _check_directory_writable(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    probe = directory / f".preflight-{uuid.uuid4().hex}.tmp"
    try:
        probe.write_bytes(b"ok")
        os.chmod(probe, 0o600)
    finally:
        if probe.exists():
            probe.unlink()


def check_storage_paths(database_path: Path, backup_directory: Path) -> CheckResult:
    """Проверяет запись в рабочие каталоги и целостность существующей SQLite-базы."""
    database = Path(database_path)
    backups = Path(backup_directory)
    try:
        _check_directory_writable(database.parent)
        _check_directory_writable(backups)
        if database.exists():
            uri = f"{database.resolve().as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
                result = connection.execute("PRAGMA integrity_check").fetchall()
            if result != [("ok",)]:
                return _failed("Локальное хранилище", "существующая SQLite-база повреждена")
    except (OSError, sqlite3.Error):
        return _failed(
            "Локальное хранилище",
            "нет доступа к базе или каталогу резервных копий",
        )
    return _ok("Локальное хранилище", "пути доступны, SQLite исправна")


def resolve_executable(executable: str) -> str | None:
    configured = Path(executable)
    if configured.is_file():
        return str(configured.resolve())
    return shutil.which(executable)


def check_rclone_configuration(
    *,
    enabled: bool,
    backup_enabled: bool,
    destination: str | None,
    executable: str,
    config_file: Path | None,
) -> CheckResult:
    if not enabled:
        return _ok("Внешние резервные копии", "выключены")
    if not backup_enabled:
        return _failed("Внешние резервные копии", "локальные копии выключены")
    if not destination or not destination.strip():
        return _failed("Внешние резервные копии", "не указан путь назначения")
    if resolve_executable(executable) is None:
        return _failed("Внешние резервные копии", "rclone не найден")
    if config_file and not Path(config_file).is_file():
        return _failed("Внешние резервные копии", "rclone.conf не найден")
    return _ok("Внешние резервные копии", "конфигурация найдена")


def check_rclone_access(
    *,
    destination: str,
    executable: str,
    config_file: Path | None,
    timeout_seconds: int,
) -> CheckResult:
    """Выполняет безопасный read-only запрос к настроенному remote."""
    resolved_executable = resolve_executable(executable)
    if resolved_executable is None:
        return _failed("Google Drive / rclone", "rclone не найден")

    temporary_directory = None
    config_for_run = None
    if config_file:
        try:
            temporary_directory = tempfile.TemporaryDirectory(
                prefix="appointment-bot-preflight-rclone-"
            )
            config_for_run = Path(temporary_directory.name) / "rclone.conf"
            shutil.copyfile(config_file, config_for_run)
            os.chmod(config_for_run, 0o600)
        except OSError:
            if temporary_directory:
                temporary_directory.cleanup()
            return _failed("Google Drive / rclone", "не удалось подготовить rclone.conf")

    command = [
        resolved_executable,
        "lsf",
        destination,
        "--max-depth",
        "1",
    ]
    if config_for_run:
        command.extend(["--config", str(config_for_run)])

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _failed("Google Drive / rclone", "проверка подключения не выполнена")
    finally:
        if temporary_directory:
            temporary_directory.cleanup()

    if completed.returncode != 0:
        return _failed(
            "Google Drive / rclone",
            f"remote недоступен, код rclone: {completed.returncode}",
        )
    return _ok("Google Drive / rclone", "remote доступен")


async def check_telegram_access(token: str) -> CheckResult:
    from telegram import Bot

    initialized = False
    try:
        bot = Bot(token=token)
        await bot.initialize()
        initialized = True
        return _ok("Telegram API", "токен принят")
    except Exception:
        return _failed("Telegram API", "не удалось проверить токен")
    finally:
        if initialized:
            await bot.shutdown()


async def check_calendar_access() -> CheckResult:
    from . import google_calendar_client as client

    try:
        token = await client.get_valid_token()
        response = await client.request_with_retry(
            client.get_http_client(), "get", client.events_url(),
            headers={"Authorization": f"Bearer {token}"},
            params={"maxResults": 1, "fields": "accessRole"},
        )
        response.raise_for_status()
        role = response.json().get("accessRole")
        if role not in {"writer", "owner", "writerWithoutPrivateAccess"}:
            return _failed("Google Calendar", "нет разрешения изменять встречи")
        return _ok("Google Calendar", "доступ к изменению мероприятий подтверждён без записи")
    except Exception:
        return _failed("Google Calendar", "нет доступа к рабочему календарю")
    finally:
        await client.close_http_client()


def _print_results(results: Sequence[CheckResult]) -> None:
    for result in results:
        icon = "OK" if result.ok else "ERROR"
        print(f"[{icon}] {result.name}: {result.message}")


async def run_preflight(online: bool = False) -> list[CheckResult]:
    from . import config
    from .practice import SetupError
    try:
        config.initialize_runtime()
    except SetupError as exc:
        return [_failed("Конфигурация", str(exc))]
    except (EnvironmentError, ValueError):
        return [
            _failed(
                "Конфигурация",
                "проверьте practice.toml и файлы в secrets",
            )
        ]

    results = [
        check_required_values({
            "TELEGRAM_TOKEN": config.settings.TELEGRAM_TOKEN,
            "CALENDAR_ID": config.settings.CALENDAR_ID,
            "BOT_CONTACT_TG_USERNAME": config.settings.BOT_CONTACT_TG_USERNAME,
        }),
        check_service_account_file(config.SERVICE_ACCOUNT_FILE_PATH),
        check_storage_paths(
            config.DATABASE_FILE_PATH,
            config.BACKUP_DIRECTORY_PATH,
        ),
        check_rclone_configuration(
            enabled=config.settings.BACKUP_REMOTE_ENABLED,
            backup_enabled=config.settings.BACKUP_ENABLED,
            destination=config.settings.BACKUP_REMOTE_DESTINATION,
            executable=config.settings.RCLONE_EXECUTABLE,
            config_file=config.RCLONE_CONFIG_FILE_PATH,
        ),
    ]

    if all(result.ok for result in results):
        from . import google_calendar_client
        try:
            google_calendar_client.initialize_credentials()
        except google_calendar_client.CalendarServiceError:
            results.append(_failed("Google", "не удаётся разобрать ключ. Проверьте исходный JSON."))
    if not online or not all(result.ok for result in results):
        return results

    online_results = await asyncio.gather(
        check_telegram_access(config.settings.TELEGRAM_TOKEN),
        check_calendar_access(),
    )
    results.extend(online_results)

    if config.settings.BACKUP_REMOTE_ENABLED:
        results.append(
            await asyncio.to_thread(
                check_rclone_access,
                destination=config.settings.BACKUP_REMOTE_DESTINATION,
                executable=config.settings.RCLONE_EXECUTABLE,
                config_file=config.RCLONE_CONFIG_FILE_PATH,
                timeout_seconds=config.settings.BACKUP_REMOTE_TIMEOUT_SECONDS,
            )
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Проверяет конфигурацию и зависимости до запуска бота."
    )
    parser.add_argument(
        "--online",
        action="store_true",
        help="дополнительно проверить Telegram, Google Calendar и rclone remote",
    )
    args = parser.parse_args()
    if os.environ.get("APPOINTMENT_BOT_TEST_MODE") == "1":
        print("Запустите проверку вне тестового окружения.")
        return 1
    results = asyncio.run(run_preflight(online=args.online))
    _print_results(results)
    if all(result.ok for result in results):
        print("Предварительная проверка завершена успешно.")
        return 0
    print("Предварительная проверка обнаружила ошибки.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
