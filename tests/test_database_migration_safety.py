"""Fault injection on early revisions with real SQLite transaction boundaries."""

from contextlib import contextmanager

import pytest
from alembic import command
from sqlalchemy import create_engine, event

from appointment_bot.migrations import _make_config, current_revision, upgrade_database


BASE = "0001_initial"
TARGET = "0002_persistent_broadcasts"


def _snapshot(engine):
    with engine.connect() as connection:
        schema = tuple(connection.exec_driver_sql("SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
        clients = tuple(connection.exec_driver_sql("SELECT * FROM clients ORDER BY chat_id"))
        revision = tuple(connection.exec_driver_sql("SELECT * FROM alembic_version"))
    return schema, clients, revision


@contextmanager
def _fail(engine, prefix, timing="after"):
    fired = []

    def fail(conn, cursor, statement, parameters, context, executemany):
        if " ".join(statement.split()).startswith(prefix):
            fired.append(True)
            raise RuntimeError("synthetic migration interruption")

    signal = timing + "_cursor_execute"
    event.listen(engine, signal, fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic migration interruption"):
            yield
        assert fired == [True]
    finally:
        event.remove(engine, signal, fail)


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'early.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id,name) VALUES (101,'Synthetic preserved')")
    yield engine
    engine.dispose()


@pytest.mark.parametrize("prefix", [
    "CREATE TABLE broadcasts", "CREATE INDEX ix_broadcasts_status",
    "CREATE TABLE broadcast_recipients", "CREATE INDEX ix_broadcast_recipients_broadcast_status",
    "UPDATE alembic_version",
])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_early_upgrade_is_atomic_and_retryable(legacy, prefix, timing):
    before = _snapshot(legacy)
    with _fail(legacy, prefix, timing):
        upgrade_database(legacy, TARGET)
    assert _snapshot(legacy) == before
    assert current_revision(legacy) == BASE
    assert upgrade_database(legacy, TARGET) == TARGET


@pytest.mark.parametrize("prefix", [
    "DROP INDEX ix_broadcast_recipients_broadcast_status", "DROP TABLE broadcast_recipients",
    "DROP INDEX ix_broadcasts_status", "DROP TABLE broadcasts", "UPDATE alembic_version",
])
def test_early_downgrade_rolls_back_schema_and_revision(legacy, prefix):
    upgrade_database(legacy, TARGET)
    before = _snapshot(legacy)
    with _fail(legacy, prefix):
        with legacy.connect() as connection:
            command.downgrade(_make_config(connection), BASE)
    assert _snapshot(legacy) == before
    with legacy.connect() as connection:
        command.downgrade(_make_config(connection), BASE)
    assert current_revision(legacy) == BASE


@pytest.mark.parametrize("base,target,prefix", [
    ("0002_persistent_broadcasts", "0003_recurring_booking_skips", "CREATE TABLE recurring_booking_skips"),
    ("0003_recurring_booking_skips", "0004_user_blocks", "CREATE TABLE blocked_users"),
    ("0004_user_blocks", "0005_pending_reschedules", "CREATE TABLE pending_reschedules"),
    ("0005_pending_reschedules", "0006_notification_outbox", "CREATE TABLE notification_outbox"),
    ("0006_notification_outbox", "0007_waitlist", "CREATE TABLE waitlist_offers"),
    ("0007_waitlist", "0008_notification_indexes", "CREATE INDEX ix_notification_outbox_recipient_status"),
    ("0008_notification_indexes", "0009_recurring_pauses", "CREATE TABLE recurring_pauses"),
    ("0009_recurring_pauses", "0010_recurring_frequency", "ALTER TABLE recurring_bookings ADD COLUMN interval_weeks"),
    ("0018_query_indexes", "0019_recurring_operations", "CREATE TABLE pending_recurring_operations"),
    ("0019_recurring_operations", "0020_reminder_occurrences", "ALTER TABLE sent_reminders ADD COLUMN occurrence_start"),
    ("0020_reminder_occurrences", "0021_meeting_history", "CREATE TABLE meeting_history_profiles"),
])
def test_other_early_ddl_failures_restore_previous_schema(legacy, base, target, prefix):
    upgrade_database(legacy, base)
    before = _snapshot(legacy)
    with _fail(legacy, prefix):
        upgrade_database(legacy, target)
    assert _snapshot(legacy) == before
    assert upgrade_database(legacy, target) == target


@pytest.mark.parametrize("physical_begin", [False, True])
def test_caller_owned_transaction_is_not_committed_or_nested(legacy, physical_begin):
    before = _snapshot(legacy)
    begins = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("BEGIN"):
            begins.append(statement)

    event.listen(legacy, "before_cursor_execute", observe)
    try:
        with legacy.connect() as connection:
            transaction = connection.begin()
            if physical_begin:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            command.upgrade(_make_config(connection), TARGET)
            assert begins == ["BEGIN IMMEDIATE"]
            assert connection.connection.driver_connection.in_transaction
            transaction.rollback()
        assert _snapshot(legacy) == before
    finally:
        event.remove(legacy, "before_cursor_execute", observe)
