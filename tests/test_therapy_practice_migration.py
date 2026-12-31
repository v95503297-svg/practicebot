"""Additive migration from saved goals: interruption, rollback and backup."""

import pytest
from alembic import command
from sqlalchemy import create_engine, event

from appointment_bot.backups import DatabaseBackupService, restore_database, verify_restore
from appointment_bot.migrations import _make_config, upgrade_database
from test_client_archive_migration import _snapshot

BASE, TARGET = "0024_therapy_goals", "0025_therapy_practices"


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "goals.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO goal_reminder_preferences (chat_id,generation,version,timezone_name,weekdays_mask) "
                                   "VALUES (101,?,?,?,1)", ("a" * 32, "b" * 32, "Europe/Berlin"))
        connection.exec_driver_sql("INSERT INTO therapy_goals VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("c" * 32, 101, "a" * 32, "Synthetic title", "PRIVATE_DESCRIPTION", 101, "client", 101, "d" * 32, 1, 1))
    yield engine, path
    engine.dispose()


def test_upgrade_default_off_existing_goals_unchanged_backup_and_empty_downgrade(legacy, tmp_path):
    engine, path = legacy
    before = _snapshot(engine)
    upgrade_database(engine, TARGET)
    after = _snapshot(engine)
    for table, rows in before[1].items():
        if table != "alembic_version":
            assert after[1][table] == rows
    assert after[1]["therapy_practices"] == after[1]["practice_reminder_preferences"] == ()
    upgrade_database(engine, TARGET)
    assert _snapshot(engine) == after
    backup = DatabaseBackupService(path, tmp_path / "backups").create_backup()
    restored_path = tmp_path / "restored.sqlite3"
    restore_database(backup.path, restored_path)
    verify_restore(restored_path)
    restored = create_engine(f"sqlite:///{restored_path.as_posix()}")
    try:
        assert _snapshot(restored) == after
    finally:
        restored.dispose()
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)
    assert _snapshot(engine) == before


@pytest.mark.parametrize("table", ["therapy_practices", "practice_reminder_preferences"])
def test_populated_tables_cannot_be_downgraded(legacy, table):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        source = "therapy_goals" if table == "therapy_practices" else "goal_reminder_preferences"
        connection.exec_driver_sql(f"INSERT INTO {table} SELECT * FROM {source}")
    before = _snapshot(engine)
    with engine.connect() as connection, pytest.raises(RuntimeError, match="Cannot discard"):
        command.downgrade(_make_config(connection), BASE)
    assert _snapshot(engine) == before


def test_interrupted_migration_can_retry_without_changing_goals(legacy):
    engine, _ = legacy
    before = _snapshot(engine)
    def fail(connection, cursor, statement, parameters, context, executemany):
        if " ".join(statement.split()).startswith("CREATE TABLE practice_reminder_preferences"):
            raise RuntimeError("synthetic interruption")
    event.listen(engine, "after_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic interruption"):
            upgrade_database(engine, TARGET)
    finally:
        event.remove(engine, "after_cursor_execute", fail)
    assert _snapshot(engine) == before
    assert upgrade_database(engine, TARGET) == TARGET
