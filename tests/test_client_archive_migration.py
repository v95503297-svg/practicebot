"""Archive schema preserves old data and refuses to discard version tombstones."""

import sqlite3

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect

from appointment_bot.backups import DatabaseBackupService, restore_database
from appointment_bot.migrations import _make_config, current_revision, upgrade_database


BASE = "0015_second_reminder"
TARGET = "0016_client_archives"


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO clients (chat_id, name, reminder_hours, second_reminder_hours) "
            "VALUES (101, 'Synthetic preserved', 24, 1), (202, 'Synthetic disabled', NULL, NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO recurring_bookings (id,chat_id,day_of_week,time) VALUES (7,101,1,'12:00')"
        )
        connection.exec_driver_sql(
            "INSERT INTO sent_reminders (event_id,chat_id,reminder_hours,sent_at) "
            "VALUES ('synthetic-event',101,24,'2030-01-02 12:00:00')"
        )
        connection.exec_driver_sql("CREATE TABLE legacy_extra (id INTEGER PRIMARY KEY, value BLOB)")
        connection.exec_driver_sql("INSERT INTO legacy_extra VALUES (1,X'0001')")
    yield engine, path
    engine.dispose()


def _snapshot(engine):
    with engine.connect() as connection:
        schema = tuple(connection.exec_driver_sql(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        ))
        rows = {
            name: tuple(connection.exec_driver_sql('SELECT * FROM "' + name.replace('"', '""') + '"'))
            for kind, name, _, _ in schema if kind == "table"
        }
        assert connection.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)]
    return schema, rows


def _downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def test_upgrade_is_idempotent_additive_and_does_not_archive_existing_clients(legacy):
    engine, _ = legacy
    before = _snapshot(engine)
    assert upgrade_database(engine, TARGET) == TARGET
    after = _snapshot(engine)
    assert after[1]["client_archives"] == ()
    for table, rows in before[1].items():
        if table != "alembic_version":
            assert after[1][table] == rows
    columns = {column["name"] for column in inspect(engine).get_columns("client_archives")}
    assert columns == {"chat_id", "archived", "version", "updated_at", "updated_by"}
    assert upgrade_database(engine, TARGET) == TARGET
    assert _snapshot(engine) == after
    _downgrade(engine)
    assert current_revision(engine) == BASE
    assert _snapshot(engine) == before


@pytest.mark.parametrize("archived", [0, 1])
def test_downgrade_refuses_any_archive_row_including_restored_or_orphan_marker(legacy, archived):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO client_archives (chat_id,archived,version,updated_at,updated_by) VALUES (909,?,?,1,1001)",
            (archived, "a" * 32),
        )
    before = _snapshot(engine)
    with pytest.raises(RuntimeError, match="client archive records"):
        _downgrade(engine)
    assert _snapshot(engine) == before


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("point", ["after_ddl", "before_revision", "after_revision"])
def test_interruption_restores_all_schema_rows_and_revision_and_can_retry(legacy, direction, point):
    engine, _ = legacy
    if direction == "downgrade":
        upgrade_database(engine, TARGET)
    before = _snapshot(engine)
    target = "CREATE TABLE client_archives" if direction == "upgrade" else "DROP TABLE client_archives"
    timing = "before_cursor_execute" if point == "before_revision" else "after_cursor_execute"
    fired = []

    def fail(connection, cursor, statement, parameters, context, executemany):
        normalized = " ".join(statement.split())
        prefix = target if point == "after_ddl" else "UPDATE alembic_version"
        if normalized.startswith(prefix):
            fired.append(True)
            raise RuntimeError("synthetic archive migration interruption")

    event.listen(engine, timing, fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic archive migration interruption"):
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


def test_backup_restore_keeps_archived_and_restored_markers_and_existing_data(legacy, tmp_path):
    engine, path = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO client_archives (chat_id,archived,version,updated_at,updated_by) VALUES (101,1,?,1,1001),(202,0,?,2,1001)",
            ("a" * 32, "b" * 32),
        )
    before = _snapshot(engine)
    backup = DatabaseBackupService(path, tmp_path / "backups").create_backup()
    restored = tmp_path / "restored.sqlite3"
    restore_database(backup.path, restored)
    copy = create_engine(f"sqlite:///{restored.as_posix()}")
    try:
        assert _snapshot(copy) == before
    finally:
        copy.dispose()
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT chat_id,archived FROM client_archives ORDER BY chat_id").fetchall() == [(101, 1), (202, 0)]
