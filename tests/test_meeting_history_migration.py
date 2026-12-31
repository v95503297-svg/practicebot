"""A schema-only migration; existing data and import epochs are preserved."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect

from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.database_schema import schema_for_revision, validate_schema
from test_therapist_absence_migration_atomicity import _assert_legacy_preserved, _fail_at, _snapshot

BASE = "0020_reminder_occurrences"
TARGET = "0021_meeting_history"
TABLES = {"meeting_records", "meeting_history_changes", "meeting_history_profiles"}


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'history-migration.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (101, 'Synthetic one'), (202, 'Synthetic two')")
        connection.exec_driver_sql("INSERT INTO appointment_activity (key,chat_id,action,created_at) VALUES ('old',101,'booked',1)")
    yield engine
    engine.dispose()


def downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def test_schema_ledger_import_epochs_and_idempotent_upgrade(legacy):
    original = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, original)
    expected = schema_for_revision(TARGET)
    schema = inspect(legacy)
    for name in TABLES:
        assert {column["name"] for column in schema.get_columns(name)} == expected[name]
    with legacy.connect() as connection:
        rows = connection.exec_driver_sql("SELECT chat_id,legacy_import_allowed,created_at,generation,revision FROM meeting_history_profiles ORDER BY chat_id").all()
        assert [row[:2] for row in rows] == [(101, 1), (202, 1)]
        assert all(row[2] > 0 and len(row[3]) == 32 and row[4] == 0 for row in rows)
        assert rows[0][3] != rows[1][3]
        validate_schema(connection.connection.driver_connection)
    completed = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    assert _snapshot(legacy) == completed


@pytest.mark.parametrize("point", [("after", "CREATE TABLE meeting_history_profiles"),
                                   ("after", "CREATE TABLE meeting_records"),
                                   ("after", "CREATE TABLE meeting_history_changes"),
                                   ("after", "INSERT INTO meeting_history_profiles"),
                                   ("before", "UPDATE alembic_version")])
def test_failed_upgrade_is_atomic_and_retryable(legacy, point):
    before = _snapshot(legacy)
    with _fail_at(legacy, point, TARGET):
        upgrade_database(legacy, TARGET)
    assert current_revision(legacy) == BASE and _snapshot(legacy) == before
    assert upgrade_database(legacy, TARGET) == TARGET


def test_empty_downgrade_and_nonempty_refusal(legacy):
    upgrade_database(legacy, TARGET)
    downgrade(legacy)
    assert current_revision(legacy) == BASE
    upgrade_database(legacy, TARGET)
    with legacy.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO meeting_records (meeting_id,chat_id,calendar_key,event_id,start_iso,end_iso,identity,recurring,state,source,actor,reason,created_at,updated_at) "
            "VALUES ('synthetic',101,'synthetic','synthetic','2026-09-01T10:00:00Z',NULL,NULL,0,'uncertain','legacy','unknown',NULL,1,1)")
    before = _snapshot(legacy)
    with pytest.raises(RuntimeError, match="Cannot downgrade"):
        downgrade(legacy)
    assert _snapshot(legacy) == before and current_revision(legacy) == TARGET
