"""Quarter-hour schema, defaults and sent receipts must migrate atomically."""

import sqlite3

import pytest
from alembic import command
from sqlalchemy import BigInteger, Column, Float, Integer, String, Table, create_engine, event, inspect
from sqlalchemy.orm import Session, registry

from appointment_bot.backups import DatabaseBackupService, restore_database
from appointment_bot.database_models import Base, Client, SentReminder
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.repositories import SentReminderRepository


BASE = "0016_client_archives"
TARGET = "0017_short_reminders"


# This historical revision predates newer Client columns. Keep a deliberately
# small mapping for its ORM-default behavior, while sharing the current reminder
# type/default declarations so evaluating explicit None remains covered. The
# metadata branch below still exercises the complete current Client mapping.
_historical_registry = registry()
_primary_reminder = Client.__table__.c.reminder_hours
_historical_clients = Table(
    "clients", _historical_registry.metadata,
    Column("chat_id", BigInteger, primary_key=True),
    Column("name", String, nullable=False),
    Column("reminder_hours", _primary_reminder.type.copy(), nullable=True,
           default=_primary_reminder.default.arg,
           server_default=_primary_reminder.server_default.arg),
    Column("second_reminder_hours", Client.__table__.c.second_reminder_hours.type.copy(), nullable=True),
)


class HistoricalClient:
    pass


_historical_registry.map_imperatively(HistoricalClient, _historical_clients)


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "reminders.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO clients (chat_id, name, reminder_hours, second_reminder_hours) VALUES "
            "(101, 'Synthetic enabled', 24, 1), (102, 'Synthetic disabled', NULL, NULL), "
            "(103, 'Synthetic legacy', 72, 6), (104, 'Synthetic zero', 0, -1)"
        )
        connection.exec_driver_sql(
            "INSERT INTO sent_reminders (event_id, chat_id, reminder_hours, sent_at) VALUES "
            "('synthetic-event', 101, 24, '2030-01-02 12:00:00'), "
            "('synthetic-event', 101, 1, '2030-01-03 11:00:00')"
        )
    yield engine, path
    engine.dispose()


def _snapshot(engine):
    with engine.connect() as connection:
        schema = tuple(connection.exec_driver_sql(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ))
        clients = tuple(connection.exec_driver_sql(
            "SELECT chat_id, name, reminder_hours, second_reminder_hours FROM clients ORDER BY chat_id"
        ))
        sent = tuple(connection.exec_driver_sql(
            "SELECT * FROM sent_reminders ORDER BY event_id, chat_id, reminder_hours"
        ))
        pending = tuple(connection.exec_driver_sql("SELECT * FROM pending_reschedules ORDER BY chat_id"))
        revision = tuple(connection.exec_driver_sql("SELECT * FROM alembic_version"))
        assert connection.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)]
    return schema, clients, sent, pending, revision


def _downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def _remove_fractional_preferences(engine):
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET reminder_hours = 24")


def test_upgrade_sets_first_reminder_for_all_clients_preserving_second_and_receipts(legacy):
    engine, _ = legacy
    before = _snapshot(engine)
    assert upgrade_database(engine, TARGET) == TARGET
    after = _snapshot(engine)
    assert after[1] == tuple((row[0], row[1], 0.25, row[3]) for row in before[1])
    assert after[2] == before[2]
    assert after[3] == before[3]
    inspector = inspect(engine)
    for table, columns in (
        ("clients", {"reminder_hours", "second_reminder_hours"}),
        ("sent_reminders", {"reminder_hours"}),
    ):
        assert all(isinstance(column["type"], Float) for column in inspector.get_columns(table)
                   if column["name"] in columns)
    assert inspector.get_pk_constraint("sent_reminders")["constrained_columns"] == [
        "event_id", "chat_id", "reminder_hours",
    ]


def test_upgrade_rerun_preserves_later_optout_and_new_choices(legacy):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET reminder_hours = NULL WHERE chat_id = 101")
        connection.exec_driver_sql(
            "UPDATE clients SET reminder_hours = 3, second_reminder_hours = 0.25 WHERE chat_id = 102"
        )
    before = _snapshot(engine)
    assert upgrade_database(engine, TARGET) == TARGET
    assert _snapshot(engine) == before


@pytest.mark.parametrize("schema_source", ["migration", "metadata"])
def test_new_client_defaults_distinguish_omission_from_explicit_none(tmp_path, schema_source):
    engine = create_engine(f"sqlite:///{(tmp_path / 'defaults.sqlite3').as_posix()}")
    try:
        upgrade_database(engine, TARGET) if schema_source == "migration" else Base.metadata.create_all(engine)
        model = HistoricalClient if schema_source == "migration" else Client
        with Session(engine) as session:
            session.add_all([
                model(chat_id=201, name="Synthetic default"),
                model(chat_id=202, name="Synthetic off", reminder_hours=None),
                model(chat_id=203, name="Synthetic explicit", reminder_hours=6, second_reminder_hours=0.25),
            ])
            session.commit()
        with engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (204, 'Synthetic SQL default')")
            connection.exec_driver_sql(
                "INSERT INTO clients (chat_id, name, reminder_hours) VALUES (205, 'Synthetic SQL off', NULL)"
            )
        with Session(engine) as session:
            assert [(row.chat_id, row.reminder_hours, row.second_reminder_hours)
                    for row in session.query(model).order_by(model.chat_id)] == [
                (201, 0.25, None), (202, None, None), (203, 6, 0.25),
                (204, 0.25, None), (205, None, None),
            ]
        if schema_source == "migration":
            assert current_revision(engine) == TARGET
    finally:
        engine.dispose()


def test_orm_normalizes_whole_hours_preserving_snapshots_and_sent_keys(legacy):
    engine, _ = legacy
    # Current ORM includes later receipt columns; fractional-hour behavior
    # introduced by TARGET must remain compatible after subsequent migrations.
    upgrade_database(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET reminder_hours = 24 WHERE chat_id = 101")
    with Session(engine) as session:
        client = session.get(Client, 101)
        assert type(client.reminder_hours) is int
        assert type(client.second_reminder_hours) is int
        repository = SentReminderRepository(session)
        before = repository.get_sent_keys(["synthetic-event"])
        assert before == {("synthetic-event", 101, 1), ("synthetic-event", 101, 24)}
        assert all(type(row[2]) is int for row in before)
        assert repository.was_sent("synthetic-event", 101, 24)
        assert repository.mark_sent("synthetic-event", 101, 0.25)
        assert repository.was_sent("synthetic-event", 101, 0.25)
        assert repository.get_sent_keys(["synthetic-event"]) == before | {("synthetic-event", 101, 0.25)}
        assert type(session.get(SentReminder, ("synthetic-event", 101, 0.25)).reminder_hours) is float


@pytest.mark.parametrize("value", [None, "bad", 0.25, 0.5, float("inf")])
def test_orm_read_preserves_non_integral_or_invalid_values_for_shared_validation(legacy, value):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET second_reminder_hours = ? WHERE chat_id = 101", (value,))
    with Session(engine) as session:
        # Project only the historical column but keep the runtime type's result
        # conversion, without SELECTing fields from later schema revisions.
        stored = session.query(Client.second_reminder_hours).filter(Client.chat_id == 101).scalar()
        assert type(stored) is type(value)
        assert stored == value
    assert current_revision(engine) == TARGET


@pytest.mark.parametrize("table,column", [
    ("clients", "reminder_hours"), ("clients", "second_reminder_hours"), ("sent_reminders", "reminder_hours"),
])
@pytest.mark.parametrize("value", [0.25, 1.5])
def test_downgrade_refuses_fractional_preferences_or_receipts_without_changes(legacy, table, column, value):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    _remove_fractional_preferences(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"UPDATE {table} SET {column} = ? WHERE chat_id = 101"
                                   + (" AND reminder_hours = 24" if table == "sent_reminders" else ""), (value,))
    before = _snapshot(engine)
    with pytest.raises(RuntimeError, match="fractional reminder"):
        _downgrade(engine)
    assert _snapshot(engine) == before


def test_safe_downgrade_preserves_whole_hours_receipts_and_removes_default(legacy):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    _remove_fractional_preferences(engine)
    before = _snapshot(engine)
    _downgrade(engine)
    after = _snapshot(engine)
    assert after[1:4] == before[1:4]
    assert current_revision(engine) == BASE
    columns = {column["name"]: column for column in inspect(engine).get_columns("clients")}
    assert isinstance(columns["reminder_hours"]["type"], Integer)
    assert isinstance(columns["second_reminder_hours"]["type"], Integer)
    assert columns["reminder_hours"]["default"] is None
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (201, 'Synthetic old writer')")
        assert connection.exec_driver_sql(
            "SELECT reminder_hours, second_reminder_hours FROM clients WHERE chat_id = 201"
        ).one() == (None, None)


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("timing", ["before_cursor_execute", "after_cursor_execute"])
def test_revision_failure_rolls_back_schema_preferences_and_receipts(legacy, direction, timing):
    engine, _ = legacy
    if direction == "downgrade":
        upgrade_database(engine, TARGET)
        _remove_fractional_preferences(engine)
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


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_pending_reschedule_guard_precedes_schema_or_preference_changes(legacy, direction):
    engine, _ = legacy
    if direction == "downgrade":
        upgrade_database(engine, TARGET)
        _remove_fractional_preferences(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO pending_reschedules (chat_id, payload) VALUES (101, ?)",
            ('{"phase":"claim","admin_actor":900,"admin_client":{"reminder_hours":24}}',),
        )
    before = _snapshot(engine)
    with pytest.raises(RuntimeError, match="pending reschedules"):
        _downgrade(engine) if direction == "downgrade" else upgrade_database(engine, TARGET)
    assert _snapshot(engine) == before


def test_backup_restore_preserves_short_preferences_and_all_receipts(legacy, tmp_path):
    engine, path = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET reminder_hours = NULL WHERE chat_id = 102")
        connection.exec_driver_sql(
            "UPDATE clients SET reminder_hours = 3, second_reminder_hours = 0.25 WHERE chat_id = 103"
        )
        connection.exec_driver_sql(
            "INSERT INTO sent_reminders (event_id, chat_id, reminder_hours, sent_at) "
            "VALUES ('synthetic-event', 101, 0.25, '2030-01-03 11:45:00')"
        )
    before = _snapshot(engine)
    backup = DatabaseBackupService(path, tmp_path / "backups").create_backup()
    restored = tmp_path / "restored.sqlite3"
    restore_database(backup.path, restored)
    restored_engine = create_engine(f"sqlite:///{restored.as_posix()}")
    try:
        assert _snapshot(restored_engine) == before
        assert upgrade_database(restored_engine, TARGET) == TARGET
        assert _snapshot(restored_engine) == before
    finally:
        restored_engine.dispose()
    with sqlite3.connect(restored) as connection:
        assert connection.execute(
            "SELECT reminder_hours FROM sent_reminders ORDER BY reminder_hours"
        ).fetchall() == [(0.25,), (1.0,), (24.0,)]
