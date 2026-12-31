"""Additive schema, rollback refusal and interruption recovery on synthetic DBs."""

import pytest
from alembic import command
from sqlalchemy import create_engine, event

from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from test_client_archive_migration import _snapshot
from test_therapy_goals import goal_db, create, CLIENT  # noqa: F401

BASE, TARGET = "0023_next_booking_reminders", "0024_therapy_goals"


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'legacy.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id,name,reminder_hours,next_booking_hours) VALUES (101,'Synthetic',NULL,NULL)")
    yield engine
    engine.dispose()


def test_additive_idempotent_default_off_and_safe_empty_downgrade(legacy):
    before = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    after = _snapshot(legacy)
    for table, rows in before[1].items():
        if table != "alembic_version":
            assert after[1][table] == rows
    assert after[1]["therapy_goals"] == after[1]["goal_reminder_preferences"] == ()
    assert upgrade_database(legacy, TARGET) == TARGET
    assert _snapshot(legacy) == after
    with legacy.connect() as connection:
        command.downgrade(_make_config(connection), BASE)
    assert _snapshot(legacy) == before


def test_nonempty_preference_cannot_be_downgraded(legacy):
    upgrade_database(legacy, TARGET)
    with legacy.begin() as connection:
        connection.exec_driver_sql("INSERT INTO goal_reminder_preferences (chat_id,generation,version,timezone_name) VALUES (101,?,?,?)",
                                   ("a" * 32, "b" * 32, "Europe/Moscow"))
    before = _snapshot(legacy)
    with legacy.connect() as connection, pytest.raises(RuntimeError, match="Cannot discard"):
        command.downgrade(_make_config(connection), BASE)
    assert _snapshot(legacy) == before


def test_interrupted_creation_is_atomic_and_retryable(legacy):
    before = _snapshot(legacy)
    def fail(connection, cursor, statement, parameters, context, executemany):
        if " ".join(statement.split()).startswith("CREATE TABLE goal_reminder_preferences"):
            raise RuntimeError("synthetic interruption")
    event.listen(legacy, "after_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic interruption"):
            upgrade_database(legacy, TARGET)
    finally:
        event.remove(legacy, "after_cursor_execute", fail)
    assert _snapshot(legacy) == before
    assert upgrade_database(legacy, TARGET) == TARGET
    assert current_revision(legacy) == TARGET


def test_real_backup_restore_preserves_goal_and_opt_in(goal_db, tmp_path):
    from appointment_bot.backups import DatabaseBackupService, restore_database, verify_restore
    from appointment_bot.goal_reminders import set_preference
    generation, _ = create(goal_db)
    set_preference(goal_db, CLIENT, generation=generation, version=None, mask=1, minute=660)
    before = _snapshot(goal_db.engine)
    backup = DatabaseBackupService(goal_db.engine.url.database, tmp_path / "backups").create_backup()
    target = tmp_path / "restored.sqlite3"
    restore_database(backup.path, target)
    verify_restore(target)
    restored = create_engine(f"sqlite:///{target.as_posix()}")
    try:
        assert _snapshot(restored) == before
    finally:
        restored.dispose()
