import datetime
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import copyfile

import pytest

from appointment_bot.backups import (
    BackupError,
    BackupValidationError,
    DatabaseBackupService,
    restore_database,
    validate_database,
    verify_restore,
)
from appointment_bot.database import Client, ClientRepository, Database


def _make_database(path) -> Database:
    db = Database(f"sqlite:///{path.as_posix()}")
    db.init_models()
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=123, name="Клиент"))
    finally:
        session.close()
    return db


def test_backup_is_created_and_can_be_restored(tmp_path):
    source_path = tmp_path / "clients.db"
    db = _make_database(source_path)
    service = DatabaseBackupService(source_path, tmp_path / "backups")

    try:
        result = service.create_backup(
            datetime.datetime(2030, 1, 2, 3, 4, tzinfo=datetime.timezone.utc)
        )
        verify_restore(result.path)

        with closing(sqlite3.connect(result.path)) as connection:
            saved_name = connection.execute(
                "SELECT name FROM clients WHERE chat_id = 123"
            ).fetchone()[0]
        assert saved_name == "Клиент"
        assert result.path.stat().st_size > 0
    finally:
        db.engine.dispose()


def test_daily_backup_is_not_duplicated(tmp_path):
    source_path = tmp_path / "clients.db"
    db = _make_database(source_path)
    service = DatabaseBackupService(source_path, tmp_path / "backups")
    now = datetime.datetime.now(datetime.timezone.utc)

    try:
        first = service.create_daily_backup(now)
        second = service.create_daily_backup(now + datetime.timedelta(hours=1))

        assert first.created is True
        assert second.created is False
        assert second.path == first.path
        assert len(list((tmp_path / "backups").glob("clients-*.sqlite3"))) == 1
    finally:
        db.engine.dispose()


def test_expired_backups_are_removed_after_successful_backup(tmp_path):
    source_path = tmp_path / "clients.db"
    db = _make_database(source_path)
    service = DatabaseBackupService(
        source_path,
        tmp_path / "backups",
        retention_days=7,
    )
    now = datetime.datetime.now(datetime.timezone.utc)

    try:
        old_result = service.create_backup(now - datetime.timedelta(days=10))
        old_timestamp = (now - datetime.timedelta(days=10)).timestamp()
        os.utime(old_result.path, (old_timestamp, old_timestamp))

        new_result = service.create_daily_backup(now)

        assert new_result.created is True
        assert new_result.removed_count == 1
        assert not old_result.path.exists()
        assert new_result.path.exists()
    finally:
        db.engine.dispose()


def test_corrupted_backup_is_rejected(tmp_path):
    corrupted_path = tmp_path / "corrupted.sqlite3"
    corrupted_path.write_bytes(b"not a sqlite database")

    with pytest.raises(BackupValidationError):
        validate_database(corrupted_path)


def test_restore_replaces_database_and_preserves_previous_file(tmp_path):
    source_path = tmp_path / "source.db"
    target_path = tmp_path / "target.db"
    source_db = _make_database(source_path)
    target_db = Database(f"sqlite:///{target_path.as_posix()}")
    target_db.init_models()
    target_session = target_db.get_session()
    try:
        ClientRepository(target_session).save(Client(chat_id=999, name="Старая база"))
    finally:
        target_session.close()
        target_db.engine.dispose()

    service = DatabaseBackupService(source_path, tmp_path / "backups")
    try:
        backup = service.create_backup().path
    finally:
        source_db.engine.dispose()

    result = restore_database(backup, target_path, replace=True)

    with closing(sqlite3.connect(target_path)) as restored:
        assert restored.execute("SELECT chat_id FROM clients").fetchall() == [(123,)]
    assert result.preserved_path is not None
    with closing(sqlite3.connect(result.preserved_path)) as preserved:
        assert preserved.execute("SELECT chat_id FROM clients").fetchall() == [(999,)]


def test_restore_refuses_to_overwrite_without_explicit_flag(tmp_path):
    source_path = tmp_path / "source.db"
    target_path = tmp_path / "target.db"
    source_db = _make_database(source_path)
    target_db = _make_database(target_path)
    service = DatabaseBackupService(source_path, tmp_path / "backups")
    try:
        backup = service.create_backup().path
    finally:
        source_db.engine.dispose()
        target_db.engine.dispose()

    with pytest.raises(BackupError, match="--replace"):
        restore_database(backup, target_path)


def _legacy_backup(path):
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE clients(chat_id INTEGER, name TEXT)")
        connection.execute("INSERT INTO clients VALUES (1, 'Backup client')")
        connection.commit()
    return path


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
def test_restore_rejects_orphan_wal_without_replaying_other_database(tmp_path, mode, replace):
    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    with closing(sqlite3.connect(backup)) as connection:
        connection.execute(f"PRAGMA journal_mode={mode}")
    previous, target = tmp_path / "previous.sqlite3", tmp_path / "target.sqlite3"
    with closing(sqlite3.connect(previous)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE clients(chat_id INTEGER, name TEXT)")
        connection.execute("INSERT INTO clients VALUES (2, 'Orphan WAL client')")
        connection.commit()
        for suffix in ("-wal", "-shm"):
            copyfile(Path(f"{previous}{suffix}"), Path(f"{target}{suffix}"))
    before = {path: path.read_bytes() for path in tmp_path.iterdir()}

    with pytest.raises(BackupError, match="служебные файлы SQLite"):
        restore_database(backup, target, replace=replace)

    assert not target.exists()
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_restore_refuses_each_orphan_sidecar_even_with_replace(tmp_path, suffix):
    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    target = tmp_path / "target.sqlite3"
    sidecar = Path(f"{target}{suffix}")
    sidecar.write_bytes(b"preserved synthetic recovery state")
    with pytest.raises(BackupError, match="служебные файлы SQLite"):
        restore_database(backup, target, replace=True)
    assert sidecar.read_bytes() == b"preserved synthetic recovery state"
    assert not target.exists()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_restore_uses_lexists_for_broken_orphan_sidecars(tmp_path, monkeypatch, suffix):
    from appointment_bot import backups

    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    target = tmp_path / "target.sqlite3"
    sidecar = Path(f"{target}{suffix}")
    try:
        sidecar.symlink_to(tmp_path / "missing-link-target")
    except OSError:
        # Windows may deny symlink creation without Developer Mode. Reproduce
        # the exact exists=False/lexists=True contract without requiring it.
        original = backups.os.path.lexists
        monkeypatch.setattr(backups.os.path, "lexists", lambda path: str(path) == str(sidecar) or original(path))
    assert not sidecar.exists() and os.path.lexists(sidecar)
    with pytest.raises(BackupError, match="служебные файлы SQLite"):
        restore_database(backup, target, replace=True)
    assert os.path.lexists(sidecar)
    assert not target.exists()


def test_restore_preserves_rollback_journal_with_original_database(tmp_path):
    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    target = _legacy_backup(tmp_path / "target.sqlite3")
    old_data = target.read_bytes()
    journal = Path(f"{target}-journal")
    journal.write_bytes(b"synthetic old rollback journal")

    result = restore_database(backup, target, replace=True)

    assert result.preserved_path.read_bytes() == old_data
    assert Path(f"{result.preserved_path}-journal").read_bytes() == b"synthetic old rollback journal"
    assert not journal.exists()
    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("SELECT * FROM clients").fetchall() == [(1, "Backup client")]


def test_restore_preserves_existing_wal_database_without_replaying_old_rows(tmp_path):
    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    previous, target = tmp_path / "previous.sqlite3", tmp_path / "target.sqlite3"
    with closing(sqlite3.connect(previous)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE clients(chat_id INTEGER, name TEXT)")
        connection.execute("INSERT INTO clients VALUES (2, 'Original WAL client')")
        connection.commit()
        for suffix in ("", "-wal", "-shm"):
            copyfile(Path(f"{previous}{suffix}"), Path(f"{target}{suffix}"))

    result = restore_database(backup, target, replace=True)

    with closing(sqlite3.connect(target)) as connection:
        assert connection.execute("SELECT * FROM clients").fetchall() == [(1, "Backup client")]
    with closing(sqlite3.connect(result.preserved_path)) as connection:
        assert connection.execute("SELECT * FROM clients").fetchall() == [(2, "Original WAL client")]


def test_restore_switch_failure_returns_original_database_and_all_journals(tmp_path, monkeypatch):
    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    target = _legacy_backup(tmp_path / "target.sqlite3")
    original = {target: target.read_bytes()}
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{target}{suffix}")
        sidecar.write_bytes(f"synthetic {suffix}".encode())
        original[sidecar] = sidecar.read_bytes()
    replace = Path.replace

    def fail_switch(path, destination):
        if ".restore-" in path.name and Path(destination) == target:
            raise OSError("synthetic replacement failure")
        return replace(path, destination)

    monkeypatch.setattr(Path, "replace", fail_switch)
    with pytest.raises(BackupError, match="Не удалось восстановить"):
        restore_database(backup, target, replace=True)
    assert {path: path.read_bytes() for path in original} == original
    assert not list(tmp_path.glob("*.before-restore-*"))
    assert not list(tmp_path.glob(".*.restore-*.tmp"))


@pytest.mark.parametrize("appeared", ["database", "-wal", "-journal"])
def test_restore_rechecks_target_after_backup_validation(tmp_path, monkeypatch, appeared):
    from appointment_bot import backups

    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    target = tmp_path / "target.sqlite3"
    competitor = target if appeared == "database" else Path(f"{target}{appeared}")
    original = backups.verify_restore

    def verify_and_create(*args, **kwargs):
        original(*args, **kwargs)
        competitor.write_bytes(b"synthetic concurrent state")

    monkeypatch.setattr(backups, "verify_restore", verify_and_create)
    with pytest.raises(BackupError):
        restore_database(backup, target)
    assert competitor.read_bytes() == b"synthetic concurrent state"
    assert not list(tmp_path.glob("*.before-restore-*"))
    assert not list(tmp_path.glob(".*.restore-*.tmp"))


def test_restore_does_not_move_a_directory_with_replace(tmp_path):
    backup = _legacy_backup(tmp_path / "backup.sqlite3")
    target = tmp_path / "target.sqlite3"
    target.mkdir()
    (target / "preserved").write_bytes(b"synthetic data")
    with pytest.raises(BackupError, match="не является файлом"):
        restore_database(backup, target, replace=True)
    assert (target / "preserved").read_bytes() == b"synthetic data"
