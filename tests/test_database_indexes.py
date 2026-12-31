"""Query indexes improve proven scans without changing retained client data."""

import pytest
from alembic import command
from sqlalchemy import create_engine, event, inspect

from appointment_bot.database_models import Base
from appointment_bot.migrations import _make_config, current_revision, upgrade_database


BASE = "0017_short_reminders"
TARGET = "0018_query_indexes"
INDEXES = (
    ("sent_reminders", "chat_id", "ix_sent_reminders_client"),
    ("broadcast_recipients", "chat_id", "ix_broadcast_recipients_client"),
    ("appointment_activity", "created_at", "ix_appointment_activity_created"),
)


def test_indexes_match_models_use_search_and_preserve_rows_on_upgrade_downgrade(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'indexes.sqlite3').as_posix()}")
    model = create_engine("sqlite:///:memory:")
    try:
        upgrade_database(engine, BASE)
        Base.metadata.create_all(model)
        with engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO sent_reminders VALUES ('event',101,0.25,'2030-01-01')")
            connection.exec_driver_sql("INSERT INTO broadcast_recipients VALUES (7,101,'sent',1,NULL,'2030-01-01')")
            connection.exec_driver_sql("INSERT INTO appointment_activity (key,chat_id,action,created_at) VALUES ('event',101,'booked',1)")
            before = {table: tuple(connection.exec_driver_sql(f"SELECT * FROM {table}")) for table, _, _ in INDEXES}
            for table, column, _ in INDEXES:
                operator = "<" if column == "created_at" else "="
                plan = connection.exec_driver_sql(f"EXPLAIN QUERY PLAN DELETE FROM {table} WHERE {column} {operator} 101").all()
                assert any("SCAN" in row[3] for row in plan)
        assert upgrade_database(engine, TARGET) == TARGET
        assert upgrade_database(engine, TARGET) == TARGET
        with engine.connect() as connection:
            for table, column, index in INDEXES:
                assert tuple(connection.exec_driver_sql(f"SELECT * FROM {table}")) == before[table]
                current = {item["name"]: item for item in inspect(engine).get_indexes(table)}
                expected = {item["name"]: item for item in inspect(model).get_indexes(table)}
                assert current == expected
                operator = "<" if column == "created_at" else "="
                plan = connection.exec_driver_sql(f"EXPLAIN QUERY PLAN DELETE FROM {table} WHERE {column} {operator} 101").all()
                assert any("SEARCH" in row[3] and index in row[3] for row in plan)
        with engine.connect() as connection:
            command.downgrade(_make_config(connection), BASE)
        with engine.connect() as connection:
            for table, _, index in INDEXES:
                assert tuple(connection.exec_driver_sql(f"SELECT * FROM {table}")) == before[table]
                assert index not in {item["name"] for item in inspect(engine).get_indexes(table)}
    finally:
        engine.dispose()
        model.dispose()


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_interrupted_index_migration_is_atomic(tmp_path, direction):
    engine = create_engine(f"sqlite:///{(tmp_path / 'interrupted.sqlite3').as_posix()}")
    try:
        revision = TARGET if direction == "downgrade" else BASE
        upgrade_database(engine, revision)
        before = {table: inspect(engine).get_indexes(table) for table, _, _ in INDEXES}

        def fail(conn, cursor, statement, parameters, context, executemany):
            if "ix_broadcast_recipients_client" in statement and statement.lstrip().startswith(("CREATE INDEX", "DROP INDEX")):
                raise RuntimeError("synthetic index failure")

        event.listen(engine, "after_cursor_execute", fail)
        try:
            with pytest.raises(RuntimeError, match="synthetic index failure"):
                if direction == "upgrade":
                    upgrade_database(engine, TARGET)
                else:
                    with engine.connect() as connection:
                        command.downgrade(_make_config(connection), BASE)
        finally:
            event.remove(engine, "after_cursor_execute", fail)
        assert current_revision(engine) == revision
        assert {table: inspect(engine).get_indexes(table) for table, _, _ in INDEXES} == before
    finally:
        engine.dispose()
