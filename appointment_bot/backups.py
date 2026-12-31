import argparse
import datetime
import logging
import os
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from . import publication_recovery as recovery

from .database_schema import LATEST_TABLES, validate_schema

logger = logging.getLogger(__name__)

# Retained public alias for callers explicitly requiring current tables. Default
# validation is revision-aware so valid historical backups remain restorable.
REQUIRED_TABLES = LATEST_TABLES
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class BackupError(RuntimeError):
    """Резервная копия не была создана или проверена."""


class BackupValidationError(BackupError):
    """Файл резервной копии не прошёл проверку восстановления."""


@dataclass(frozen=True)
class BackupResult:
    path: Path
    created: bool
    removed_count: int = 0


@dataclass(frozen=True)
class RestoreResult:
    target_path: Path
    preserved_path: Optional[Path] = None
    publication_ready: bool = False


def _open_read_only(path: Path) -> sqlite3.Connection:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=30)


def validate_database(
    database_path: Path,
    required_tables: Iterable[str] | None = None,
) -> None:
    """Проверяет целостность и поля/таблицы относительно ревизии самого файла."""
    path = Path(database_path)
    if not path.is_file():
        raise BackupValidationError(f"Файл базы не найден: {path}")

    try:
        with closing(_open_read_only(path)) as connection:
            integrity_result = connection.execute("PRAGMA integrity_check").fetchall()
            if integrity_result != [("ok",)]:
                raise BackupValidationError(
                    "SQLite integrity_check завершился с ошибкой."
                )
            try:
                validate_schema(connection, required_tables or ())
            except ValueError as error:
                raise BackupValidationError(str(error)) from None
    except BackupValidationError:
        raise
    except sqlite3.Error:
        raise BackupValidationError("Не удалось проверить схему резервной копии.") from None


def verify_restore(
    backup_path: Path,
    required_tables: Iterable[str] | None = None,
) -> None:
    """Пробно восстанавливает бэкап во временный файл и проверяет результат."""
    backup = Path(backup_path)
    restore_path = backup.parent / f".restore-check-{uuid.uuid4().hex}.sqlite3"

    try:
        with closing(_open_read_only(backup)) as source:
            with closing(sqlite3.connect(restore_path)) as target:
                source.backup(target)
        validate_database(restore_path, required_tables)
        try:
            recovery.extract(restore_path)
        except (ValueError, TypeError, KeyError) as error:
            raise BackupValidationError("Invalid publication backup evidence.") from error
    except BackupError:
        raise
    except sqlite3.Error as e:
        raise BackupValidationError(f"Пробное восстановление не выполнено: {e}") from e
    finally:
        for suffix in ("", "-shm", "-wal"):
            temporary_path = Path(f"{restore_path}{suffix}")
            if temporary_path.exists():
                temporary_path.unlink()


def _check_restore_target(target: Path, replace: bool) -> None:
    if target.exists():
        if not target.is_file():
            raise BackupError("Целевой путь восстановления не является файлом базы.")
        if not replace:
            raise BackupError(
                "Целевая база уже существует. Остановите бота и повторите с --replace."
            )
    elif any(os.path.lexists(f"{target}{suffix}") for suffix in SQLITE_SIDECAR_SUFFIXES):
        # SQLite can replay an old WAL/hot journal into an unrelated restored DB.
        # Missing main data is ambiguous: never delete or adopt its sidecars.
        raise BackupError(
            "Основной файл целевой базы отсутствует, но найдены служебные файлы SQLite. "
            "Остановите бота и отдельно проверьте оставшиеся журналы перед восстановлением."
        )


def _restore_database(
    backup_path: Path,
    target_path: Path,
    replace: bool = False,
) -> RestoreResult:
    """При остановленном боте восстанавливает БД, сохраняя прежний файл/журналы."""
    backup = Path(backup_path).resolve()
    target = Path(target_path).resolve()
    if backup == target:
        raise BackupError("Файл резервной копии и целевой файл совпадают.")
    _check_restore_target(target, replace)

    verify_restore(backup)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = target.parent / f".{target.name}.restore-{uuid.uuid4().hex}.tmp"
    preserved_path = None
    moved_sidecars: list[tuple[Path, Path]] = []

    try:
        with closing(_open_read_only(backup)) as source:
            with closing(sqlite3.connect(temporary_path)) as restored:
                source.backup(restored)
                # The bundle belongs to the archive, not the application schema.
                # Its validated contents are restored separately under the barrier.
                restored.execute(f'DROP TABLE IF EXISTS {recovery.TABLE}')
                restored.commit()
        validate_database(temporary_path)
        os.chmod(temporary_path, 0o600)

        # Verification/copying may take time. Recheck before moving any caller
        # data, including a newly appeared target when --replace was not given.
        _check_restore_target(target, replace)
        if target.exists():
            timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            preserved_path = target.with_name(f"{target.name}.before-restore-{timestamp}")
            target.replace(preserved_path)
            for suffix in SQLITE_SIDECAR_SUFFIXES:
                sidecar = Path(f"{target}{suffix}")
                if sidecar.exists():
                    preserved_sidecar = Path(f"{preserved_path}{suffix}")
                    sidecar.replace(preserved_sidecar)
                    moved_sidecars.append((sidecar, preserved_sidecar))

        temporary_path.replace(target)
    except BackupError:
        raise
    except (OSError, sqlite3.Error) as e:
        if preserved_path and preserved_path.exists() and not target.exists():
            preserved_path.replace(target)
            for original, preserved in moved_sidecars:
                if preserved.exists():
                    preserved.replace(original)
        raise BackupError(f"Не удалось восстановить базу: {e}") from e
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    logger.info("База успешно восстановлена в %s", target)
    return RestoreResult(target, preserved_path)


def restore_database(backup_path: Path, target_path: Path, replace: bool = False) -> RestoreResult:
    # Block before the first target mutation. Interrupted/legacy restores never
    # silently re-enable publication. Status of existing receipts remains readable.
    target = Path(target_path).resolve()
    if Path(backup_path).resolve() == target:
        raise BackupError('Backup and restore target must differ.')
    _check_restore_target(target, replace)
    verify_restore(Path(backup_path))
    journal = target.parent / 'therapy-publications'
    try:
        bundle = recovery.extract(backup_path)
        with recovery.barrier(journal):
            _check_restore_target(Path(target_path).resolve(), replace)
            recovery.block(journal)
            result = _restore_database(backup_path, target_path, replace)
            ready = recovery.restore(journal, bundle)
            return RestoreResult(result.target_path, result.preserved_path, ready)
    except (ValueError, OSError) as error:
        raise BackupError('Publication recovery incomplete; apply remains blocked.') from error


class DatabaseBackupService:
    def __init__(
        self,
        source_path: Path,
        backup_directory: Path,
        retention_days: int = 30,
        required_tables: Iterable[str] | None = None,
    ):
        if retention_days < 1:
            raise ValueError("retention_days должен быть больше нуля.")
        self.source_path = Path(source_path)
        self.backup_directory = Path(backup_directory)
        self.retention_days = retention_days
        self.required_tables = frozenset(required_tables or ())

    def create_daily_backup(
        self,
        now: Optional[datetime.datetime] = None,
    ) -> BackupResult:
        """Reuse today's verified copy only while publication evidence matches."""
        journal = self.source_path.resolve().parent / 'therapy-publications'
        with recovery.barrier(journal):
            return self._create_daily_backup(now)

    def _create_daily_backup(self, now):
        # Cleanup/reuse must not race another process creating a publication backup.
        current_time = now or datetime.datetime.now().astimezone()
        if current_time.tzinfo is None:
            current_time = current_time.astimezone()

        self.backup_directory.mkdir(parents=True, exist_ok=True)
        self._remove_stale_temporary_files()

        existing_backup = self._find_valid_backup_for_date(current_time)
        if existing_backup:
            removed_count = self._remove_expired_backups(current_time)
            return BackupResult(existing_backup, created=False, removed_count=removed_count)

        result = self.create_backup(current_time)
        removed_count = self._remove_expired_backups(current_time)
        return BackupResult(result.path, created=True, removed_count=removed_count)

    def create_backup(self, now: Optional[datetime.datetime] = None) -> BackupResult:
        journal = self.source_path.resolve().parent / 'therapy-publications'
        with recovery.barrier(journal):
            return self._create_backup(now, recovery.snapshot(journal))

    def _create_backup(self, now, publication_bundle) -> BackupResult:
        """Создаёт атомарную копию и принимает её только после пробного восстановления."""
        current_time = now or datetime.datetime.now().astimezone()
        if not self.source_path.is_file():
            raise BackupError(f"Исходная база не найдена: {self.source_path}")

        self.backup_directory.mkdir(parents=True, exist_ok=True)
        timestamp = current_time.strftime("%Y%m%dT%H%M%S%f%z")
        final_path = self.backup_directory / f"clients-{timestamp}.sqlite3"
        temporary_path = self.backup_directory / f".{final_path.name}.{uuid.uuid4().hex}.tmp"

        try:
            with closing(sqlite3.connect(self.source_path, timeout=30)) as source:
                with closing(sqlite3.connect(temporary_path)) as target:
                    source.backup(target, pages=256, sleep=0.05)

            recovery.embed(temporary_path, publication_bundle)
            verify_restore(temporary_path, self.required_tables)
            os.chmod(temporary_path, 0o600)
            temporary_path.replace(final_path)
        except BackupError:
            raise
        except (OSError, sqlite3.Error) as e:
            raise BackupError(f"Не удалось создать резервную копию: {e}") from e
        finally:
            if temporary_path.exists():
                temporary_path.unlink()

        logger.info("Резервная копия создана и проверена: %s", final_path)
        return BackupResult(final_path, created=True)

    def _find_valid_backup_for_date(
        self,
        current_time: datetime.datetime,
    ) -> Optional[Path]:
        candidates = sorted(
            self.backup_directory.glob("clients-*.sqlite3"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for candidate in candidates:
            modified_at = datetime.datetime.fromtimestamp(
                candidate.stat().st_mtime,
                tz=current_time.tzinfo,
            )
            if modified_at.date() != current_time.date():
                continue
            try:
                verify_restore(candidate, self.required_tables)
                journal = self.source_path.resolve().parent / 'therapy-publications'
                with recovery.barrier(journal):
                    if recovery.extract(candidate) != recovery.snapshot(journal):
                        continue
            except BackupValidationError as e:
                logger.error("Существующий бэкап не прошёл проверку %s: %s", candidate, e)
                continue
            return candidate
        return None

    def _remove_expired_backups(self, current_time: datetime.datetime) -> int:
        cutoff_timestamp = (
            current_time - datetime.timedelta(days=self.retention_days)
        ).timestamp()
        removed_count = 0
        for backup_path in self.backup_directory.glob("clients-*.sqlite3"):
            if backup_path.stat().st_mtime >= cutoff_timestamp:
                continue
            backup_path.unlink()
            removed_count += 1
            logger.info("Удалена устаревшая резервная копия: %s", backup_path)
        return removed_count

    def _remove_stale_temporary_files(self) -> None:
        for pattern in (".*.tmp", ".restore-check-*.sqlite3*"):
            for temporary_path in self.backup_directory.glob(pattern):
                if temporary_path.is_file():
                    temporary_path.unlink()


def _run_cli() -> int:
    parser = argparse.ArgumentParser(description="Проверка и восстановление базы бота.")
    commands = parser.add_subparsers(dest="command", required=True)

    verify_parser = commands.add_parser("verify", help="Пробно восстановить и проверить бэкап")
    verify_parser.add_argument("backup", type=Path)

    restore_parser = commands.add_parser("restore", help="Восстановить рабочую базу")
    restore_parser.add_argument("backup", type=Path)
    restore_parser.add_argument("target", type=Path)
    restore_parser.add_argument(
        "--replace",
        action="store_true",
        help="заменить существующую базу, сохранив её копию before-restore",
    )
    args = parser.parse_args()

    try:
        if args.command == "verify":
            verify_restore(args.backup)
            print(f"Резервная копия успешно восстановлена и проверена: {args.backup}")
        else:
            result = restore_database(args.backup, args.target, replace=args.replace)
            print(f"База успешно восстановлена: {result.target_path}")
            print("Publication recovery: " + ("ready; new approval epoch" if result.publication_ready else "BLOCKED; incomplete/legacy history"))
            if result.preserved_path:
                print(f"Предыдущая база сохранена: {result.preserved_path}")
    except BackupError as e:
        print(f"Ошибка: {e}")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(_run_cli())
