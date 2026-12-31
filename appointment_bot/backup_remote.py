"""Выгрузка проверенных резервных копий во внешнее хранилище через rclone."""

import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


class RemoteBackupError(RuntimeError):
    """Проверенный локальный бэкап не удалось сохранить во внешнем хранилище."""


@dataclass(frozen=True)
class RemoteBackupResult:
    local_path: Path
    remote_path: str


class RcloneBackupStorage:
    """Копирует один файл в настроенный rclone remote."""

    def __init__(
            self,
            destination: str,
            executable: str = "rclone",
            config_file: Path | None = None,
            timeout_seconds: int = 300,
            max_attempts: int = 3,
    ):
        normalized_destination = destination.strip().rstrip("/")
        if not normalized_destination:
            raise ValueError("Не указан путь внешнего хранилища rclone.")
        if timeout_seconds < 1:
            raise ValueError("Тайм-аут внешнего бэкапа должен быть больше нуля.")
        if max_attempts < 1:
            raise ValueError("Число попыток внешнего бэкапа должно быть больше нуля.")

        self.destination = normalized_destination
        self.executable = executable
        self.config_file = Path(config_file) if config_file else None
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts

    def upload(self, backup_path: Path) -> RemoteBackupResult:
        """Идемпотентно копирует проверенный файл, сравнивая контрольные суммы."""
        local_path = Path(backup_path).resolve()
        if not local_path.is_file():
            raise RemoteBackupError(f"Локальная резервная копия не найдена: {local_path}")
        if self.config_file and not self.config_file.is_file():
            raise RemoteBackupError(
                f"Конфигурация rclone не найдена: {self.config_file}"
            )

        remote_path = f"{self.destination}/{local_path.name}"
        temporary_directory = None
        config_for_run = None
        if self.config_file:
            try:
                temporary_directory = tempfile.TemporaryDirectory(
                    prefix="appointment-bot-rclone-"
                )
                config_for_run = Path(temporary_directory.name) / "rclone.conf"
                shutil.copyfile(self.config_file, config_for_run)
                os.chmod(config_for_run, 0o600)
            except OSError as e:
                if temporary_directory:
                    temporary_directory.cleanup()
                raise RemoteBackupError(
                    "Не удалось подготовить временную конфигурацию rclone."
                ) from e

        command = [
            self.executable,
            "copyto",
            str(local_path),
            remote_path,
            "--checksum",
            "--retries",
            str(self.max_attempts),
            "--low-level-retries",
            str(max(3, self.max_attempts)),
        ]
        if config_for_run:
            command.extend(["--config", str(config_for_run)])

        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
            )
        except FileNotFoundError as e:
            raise RemoteBackupError(
                f"Программа rclone не найдена: {self.executable}"
            ) from e
        except subprocess.TimeoutExpired as e:
            raise RemoteBackupError(
                f"Внешний бэкап не завершился за {self.timeout_seconds} секунд."
            ) from e
        except OSError as e:
            raise RemoteBackupError("Не удалось запустить rclone.") from e
        finally:
            if temporary_directory:
                temporary_directory.cleanup()

        if completed.returncode != 0:
            logger.error(
                "rclone не загрузил резервную копию; код возврата: %s.",
                completed.returncode,
            )
            raise RemoteBackupError(
                f"rclone завершился с кодом {completed.returncode}."
            )

        logger.info("Резервная копия загружена во внешнее хранилище: %s", remote_path)
        return RemoteBackupResult(local_path=local_path, remote_path=remote_path)
