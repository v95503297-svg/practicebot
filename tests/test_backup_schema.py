"""Revision-aware backup checks use real migration schemas, never live data."""

import sqlite3

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from appointment_bot.backups import (
    BackupValidationError, DatabaseBackupService, restore_database, validate_database, verify_restore,
)
from appointment_bot.database_models import Base
from appointment_bot.database_schema import LATEST_REVISION, SCHEMA_CHANGES, schema_for_revision
from appointment_bot.migrations import _make_config, upgrade_database
from scenario_support import _clone_scenario_database


@pytest.fixture
def current(tmp_path, migrated_scenario_template):
    path = tmp_path / "current.sqlite3"
    db = _clone_scenario_database(migrated_scenario_template, path)
    yield path
    db.engine.dispose()


def test_contract_matches_each_real_revision_and_current_models(tmp_path):
    path = tmp_path / "historical.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with engine.connect() as connection:
            scripts = ScriptDirectory.from_config(_make_config(connection))
        actual_revisions = tuple(reversed([revision.revision for revision in scripts.walk_revisions()]))
        assert actual_revisions == tuple(revision for revision, _ in SCHEMA_CHANGES)
        for revision, _ in SCHEMA_CHANGES:
            assert upgrade_database(engine, revision) == revision
            inspector = inspect(engine)
            actual = {table: {column["name"] for column in inspector.get_columns(table)}
                      for table in inspector.get_table_names() if table != "alembic_version"}
            assert actual == schema_for_revision(revision)
            validate_database(path)
            verify_restore(path)
        assert schema_for_revision(LATEST_REVISION) == {
            table.name: set(table.columns.keys()) for table in Base.metadata.tables.values()
        }
    finally:
        engine.dispose()


@pytest.mark.parametrize("table", [
    "recurring_booking_skips", "pending_reschedules", "pending_recurring_operations", "notification_outbox", "client_archives",
    "session_attendance", "client_session_links", "client_booking_state", "blocked_users",
])
def test_current_backup_missing_critical_table_is_rejected_even_with_custom_minimum(current, table):
    with sqlite3.connect(current) as connection:
        connection.execute(f'DROP TABLE "{table}"')
    for required in (None, (), {"clients"}):
        with pytest.raises(BackupValidationError, match=table):
            validate_database(current, required)


@pytest.mark.parametrize("table,column", [
    ("pending_reschedules", "payload"), ("notification_outbox", "lease_token"),
    ("pending_recurring_operations", "payload"), ("pending_recurring_operations", "kind"),
    ("clients", "second_reminder_hours"), ("recurring_bookings", "anchor_date"),
    ("client_session_links", "version"), ("session_attendance", "identity"),
    ("sent_reminders", "occurrence_start"),
])
def test_current_backup_with_missing_runtime_column_is_rejected(current, table, column):
    with sqlite3.connect(current) as connection:
        columns = [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")') if row[1] != column]
        selected = ",".join(f'"{name}"' for name in columns)
        connection.execute(f'CREATE TABLE synthetic_partial AS SELECT {selected} FROM "{table}"')
        connection.execute(f'DROP TABLE "{table}"')
        connection.execute(f'ALTER TABLE synthetic_partial RENAME TO "{table}"')
    with pytest.raises(BackupValidationError, match=column):
        verify_restore(current)


@pytest.mark.parametrize("mode", ["missing", "empty", "multiple", "unknown", "wrong_column", "stale_stamp"])
def test_current_backup_without_unambiguous_known_revision_is_rejected(current, mode):
    with sqlite3.connect(current) as connection:
        if mode in ("missing", "wrong_column"):
            connection.execute("DROP TABLE alembic_version")
            if mode == "wrong_column":
                connection.execute("CREATE TABLE alembic_version (other TEXT)")
        elif mode == "empty":
            connection.execute("DELETE FROM alembic_version")
        elif mode == "multiple":
            connection.execute("INSERT INTO alembic_version VALUES ('0001_initial')")
        elif mode == "stale_stamp":
            connection.execute("UPDATE alembic_version SET version_num='0001_initial'")
        else:
            connection.execute("UPDATE alembic_version SET version_num='synthetic-private-invalid-version'")
    with pytest.raises(BackupValidationError) as caught:
        verify_restore(current)
    assert "synthetic-private-invalid-version" not in str(caught.value)


def test_minimal_real_legacy_backup_can_restore_and_upgrade_without_losing_profile(tmp_path):
    source, target = tmp_path / "legacy.sqlite3", tmp_path / "restored.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE clients (chat_id INTEGER PRIMARY KEY, name VARCHAR NOT NULL)")
        connection.execute("INSERT INTO clients VALUES (101,'Synthetic legacy')")
    validate_database(source)
    restore_database(source, target)
    engine = create_engine(f"sqlite:///{target.as_posix()}")
    try:
        assert upgrade_database(engine) == LATEST_REVISION
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT chat_id,name FROM clients").all() == [(101, "Synthetic legacy")]
    finally:
        engine.dispose()


def test_legacy_optional_table_must_have_columns_expected_by_adoption(tmp_path):
    source = tmp_path / "legacy-partial.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE clients (chat_id INTEGER PRIMARY KEY, name VARCHAR NOT NULL)")
        connection.execute("CREATE TABLE recurring_bookings (id INTEGER PRIMARY KEY)")
    with pytest.raises(BackupValidationError, match="recurring_bookings"):
        validate_database(source)


def test_new_profile_fields_without_stamp_are_not_misclassified_as_legacy(tmp_path):
    source = tmp_path / "missing-stamp.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE clients (chat_id INTEGER PRIMARY KEY, name TEXT, second_reminder_hours FLOAT)")
    with pytest.raises(BackupValidationError, match="ревизии"):
        validate_database(source)


def test_invalid_source_never_publishes_a_backup_or_replaces_target(current, tmp_path):
    with sqlite3.connect(current) as connection:
        connection.execute("DROP TABLE pending_reschedules")
    directory, target = tmp_path / "backups", tmp_path / "untouched.sqlite3"
    target.write_bytes(b"synthetic original target")
    with pytest.raises(BackupValidationError):
        DatabaseBackupService(current, directory).create_backup()
    assert not list(directory.glob("clients-*.sqlite3"))
    assert not list(directory.glob(".*.tmp"))
    with pytest.raises(BackupValidationError):
        restore_database(current, target, replace=True)
    assert target.read_bytes() == b"synthetic original target"
    assert not list(tmp_path.glob("untouched.sqlite3.before-restore-*"))


def test_explicit_required_tables_can_only_strengthen_a_valid_contract(current):
    with pytest.raises(BackupValidationError, match="synthetic_extra_required"):
        validate_database(current, {"synthetic_extra_required"})
