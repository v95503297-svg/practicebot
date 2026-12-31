"""Second reminder DDL, revision and preferences must stay recoverable together."""

import sqlite3

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect

from appointment_bot.backups import DatabaseBackupService, restore_database
from appointment_bot.migrations import _make_config, current_revision, upgrade_database


BASE = "0014_session_attendance"
TARGET = "0015_second_reminder"


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "reminders.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO clients (chat_id, name, reminder_hours) VALUES "
            "(101, 'Synthetic enabled', 24), (102, 'Synthetic disabled', NULL), (103, 'Synthetic legacy', 72)"
        )
        connection.exec_driver_sql(
            "INSERT INTO sent_reminders (event_id, chat_id, reminder_hours, sent_at) "
            "VALUES ('synthetic-event', 101, 24, '2030-01-02 12:00:00')"
        )
    yield engine, path
    engine.dispose()


def _snapshot(engine):
    with engine.connect() as connection:
        schema = tuple(connection.exec_driver_sql(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ))
        clients = tuple(connection.exec_driver_sql("SELECT * FROM clients ORDER BY chat_id"))
        sent = tuple(connection.exec_driver_sql("SELECT * FROM sent_reminders"))
        revision = tuple(connection.exec_driver_sql("SELECT * FROM alembic_version"))
        assert connection.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)]
    return schema, clients, sent, revision


def _downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def test_upgrade_preserves_old_single_disabled_legacy_values_and_receipts(legacy):
    engine, _ = legacy
    before = _snapshot(engine)
    assert upgrade_database(engine, TARGET) == TARGET
    after = _snapshot(engine)
    assert after[1] == tuple((*row, None) for row in before[1])
    assert after[2] == before[2]
    assert upgrade_database(engine, TARGET) == TARGET
    assert _snapshot(engine) == after
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name, reminder_hours) VALUES (104, 'Old writer', 3)")
        assert connection.exec_driver_sql("SELECT second_reminder_hours FROM clients WHERE chat_id=104").scalar() is None
    _downgrade(engine)
    assert current_revision(engine) == BASE
    assert "second_reminder_hours" not in {column["name"] for column in inspect(engine).get_columns("clients")}
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT reminder_hours FROM clients WHERE chat_id=104").scalar() == 3


@pytest.mark.parametrize("value", [1, 0, -1])
def test_downgrade_rejects_any_non_null_secondary_without_losing_data(legacy, value):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET second_reminder_hours=? WHERE chat_id=101", (value,))
    before = _snapshot(engine)
    with pytest.raises(RuntimeError, match="second reminder preferences"):
        _downgrade(engine)
    assert _snapshot(engine) == before


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("timing", ["before_cursor_execute", "after_cursor_execute"])
def test_revision_failure_rolls_back_column_ddl_and_all_rows(legacy, direction, timing):
    engine, _ = legacy
    if direction == "downgrade":
        upgrade_database(engine, TARGET)
    before = _snapshot(engine)
    fired = []

    def fail(connection, cursor, statement, parameters, context, executemany):
        if " ".join(statement.split()).startswith("UPDATE alembic_version"):
            fired.append(True)
            raise RuntimeError("synthetic revision failure")

    event.listen(engine, timing, fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic revision failure"):
            _downgrade(engine) if direction == "downgrade" else upgrade_database(engine, TARGET)
    finally:
        event.remove(engine, timing, fail)
    assert fired == [True]
    assert _snapshot(engine) == before
    if direction == "downgrade":
        _downgrade(engine)
        assert current_revision(engine) == BASE
    else:
        assert upgrade_database(engine, TARGET) == TARGET


def test_backup_restore_retains_two_preferences_and_independent_receipts(legacy, tmp_path):
    engine, path = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET second_reminder_hours=1 WHERE chat_id=101")
        connection.exec_driver_sql(
            "INSERT INTO sent_reminders (event_id, chat_id, reminder_hours, sent_at) "
            "VALUES ('synthetic-event', 101, 1, '2030-01-03 11:00:00')"
        )
    backup = DatabaseBackupService(path, tmp_path / "backups").create_backup()
    restored = tmp_path / "restored.sqlite3"
    restore_database(backup.path, restored)
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT reminder_hours, second_reminder_hours FROM clients WHERE chat_id=101").fetchone() == (24, 1)
        assert connection.execute("SELECT reminder_hours FROM sent_reminders ORDER BY reminder_hours").fetchall() == [(1,), (24,)]
        assert connection.execute("SELECT version_num FROM alembic_version").fetchone() == (TARGET,)
