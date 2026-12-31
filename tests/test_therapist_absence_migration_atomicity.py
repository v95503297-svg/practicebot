"""SQLite DDL and its Alembic revision must commit or roll back together."""

from collections import Counter
from contextlib import contextmanager

import pytest
from alembic import command
from sqlalchemy import create_engine, event

from appointment_bot.migrations import _make_config, current_revision, upgrade_database


BASE = "0010_recurring_frequency"
TARGET = "0011_therapist_workspace"
FEATURE_TABLES = {"therapist_absences", "appointment_activity"}
UPGRADE_DDL = [
    "CREATE TABLE therapist_absences",
    "CREATE INDEX ix_therapist_absences_dates",
    "CREATE TABLE appointment_activity",
    "CREATE INDEX ix_appointment_activity_client_created",
]
DOWNGRADE_DDL = [
    "DROP INDEX ix_appointment_activity_client_created",
    "DROP TABLE appointment_activity",
    "DROP INDEX ix_therapist_absences_dates",
    "DROP TABLE therapist_absences",
]


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _snapshot(engine):
    with engine.connect() as connection:
        schema = tuple(connection.exec_driver_sql(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ))
        rows = {
            name: Counter(connection.exec_driver_sql("SELECT * FROM " + _quote(name)))
            for kind, name, _, _ in schema if kind == "table"
        }
        assert connection.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)]
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    return schema, rows


def _assert_legacy_preserved(engine, before):
    schema, rows = _snapshot(engine)
    assert set(before[0]) - {item for item in before[0] if item[1] == "alembic_version"} <= set(schema)
    for table, records in before[1].items():
        if table != "alembic_version":
            assert rows[table] == records


def _downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'atomic.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO clients (chat_id, name, telegram_contact, reminder_hours) "
            "VALUES (101, 'Synthetic preserved', '@synthetic', 12)"
        )
        connection.exec_driver_sql(
            "INSERT INTO recurring_bookings (id, chat_id, day_of_week, time, interval_weeks, anchor_date) "
            "VALUES (7, 101, 2, '12:00', 2, '2030-01-02')"
        )
        connection.exec_driver_sql("CREATE TABLE legacy_extra (id INTEGER PRIMARY KEY, value BLOB)")
        connection.exec_driver_sql("CREATE INDEX legacy_extra_value ON legacy_extra(value)")
        connection.exec_driver_sql("CREATE VIEW legacy_view AS SELECT id FROM legacy_extra")
        connection.exec_driver_sql(
            "CREATE TRIGGER legacy_trigger AFTER INSERT ON legacy_extra BEGIN SELECT 1; END"
        )
        connection.exec_driver_sql("INSERT INTO legacy_extra VALUES (1, X'0001'), (2, NULL)")
    yield engine
    engine.dispose()


@contextmanager
def _fail_at(engine, point, target_revision):
    fired = []
    timing, statement_prefix = point
    signal = "before_cursor_execute" if timing == "before" else "after_cursor_execute"

    def fail(connection, cursor, statement, parameters, context, executemany):
        normalized = " ".join(statement.split())
        if not normalized.startswith(statement_prefix):
            return
        if statement_prefix == "UPDATE alembic_version" and target_revision not in normalized:
            return
        fired.append(True)
        raise RuntimeError("synthetic migration interruption")

    event.listen(engine, signal, fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic migration interruption"):
            yield
        assert fired == [True]
    finally:
        event.remove(engine, signal, fail)


UPGRADE_FAILURES = [("after", statement) for statement in UPGRADE_DDL] + [
    ("before", "UPDATE alembic_version"), ("after", "UPDATE alembic_version"),
]
DOWNGRADE_FAILURES = [("after", statement) for statement in DOWNGRADE_DDL] + [
    ("before", "UPDATE alembic_version"), ("after", "UPDATE alembic_version"),
]


@pytest.mark.parametrize("point", UPGRADE_FAILURES)
def test_failed_upgrade_preserves_complete_legacy_state_and_can_retry(legacy, point):
    before = _snapshot(legacy)
    with _fail_at(legacy, point, TARGET):
        upgrade_database(legacy, TARGET)
    assert current_revision(legacy) == BASE
    assert _snapshot(legacy) == before
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, before)
    completed = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    assert _snapshot(legacy) == completed


@pytest.mark.parametrize("point", DOWNGRADE_FAILURES)
def test_failed_empty_downgrade_restores_tables_indexes_and_revision(legacy, point):
    old = _snapshot(legacy)
    upgrade_database(legacy, TARGET)
    before = _snapshot(legacy)
    with _fail_at(legacy, point, BASE):
        _downgrade(legacy)
    assert current_revision(legacy) == TARGET
    assert _snapshot(legacy) == before
    _downgrade(legacy)
    assert current_revision(legacy) == BASE
    assert _snapshot(legacy) == old


@pytest.mark.parametrize("point", UPGRADE_FAILURES)
def test_upgrade_from_empty_database_can_resume_after_workspace_failure(tmp_path, point):
    engine = create_engine(f"sqlite:///{(tmp_path / 'empty.sqlite3').as_posix()}")
    try:
        with _fail_at(engine, point, TARGET):
            upgrade_database(engine, TARGET)
        assert current_revision(engine) == BASE
        assert not FEATURE_TABLES.intersection(_snapshot(engine)[1])
        assert upgrade_database(engine, TARGET) == TARGET
        assert FEATURE_TABLES <= _snapshot(engine)[1].keys()
    finally:
        engine.dispose()


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_existing_sqlite_transaction_is_not_nested_or_committed_by_revision(legacy, direction):
    if direction == "downgrade":
        upgrade_database(legacy, TARGET)
    before = _snapshot(legacy)
    begins = []

    def record_begin(connection, cursor, statement, parameters, context, executemany):
        if statement.upper().startswith("BEGIN"):
            begins.append(statement)

    event.listen(legacy, "before_cursor_execute", record_begin)
    try:
        with legacy.connect() as connection:
            transaction = connection.begin()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if direction == "upgrade":
                command.upgrade(_make_config(connection), TARGET)
            else:
                command.downgrade(_make_config(connection), BASE)
            assert connection.connection.driver_connection.in_transaction
            assert begins == ["BEGIN IMMEDIATE"]
            transaction.rollback()
        assert _snapshot(legacy) == before
    finally:
        event.remove(legacy, "before_cursor_execute", record_begin)


@pytest.mark.parametrize("table", ["therapist_absences", "appointment_activity"])
def test_nonempty_downgrade_rejection_leaves_every_value_and_index_intact(legacy, table):
    upgrade_database(legacy, TARGET)
    with legacy.begin() as connection:
        if table == "therapist_absences":
            connection.exec_driver_sql(
                "INSERT INTO therapist_absences VALUES (1, '2030-01-01', '2030-01-02', 909, 1)"
            )
        else:
            connection.exec_driver_sql(
                "INSERT INTO appointment_activity (key, chat_id, action, created_at) "
                "VALUES ('synthetic-history', 101, 'booked', 1)"
            )
    before = _snapshot(legacy)
    with pytest.raises(RuntimeError, match="Cannot downgrade"):
        _downgrade(legacy)
    assert _snapshot(legacy) == before
