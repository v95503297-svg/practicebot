import sqlite3

import pytest
from alembic import command
from sqlalchemy import inspect, text

from appointment_bot.database import Database
from appointment_bot.database_schema import LATEST_REVISION
from appointment_bot.migrations import _make_config, current_revision, upgrade_database


EXPECTED_TABLES = {
    "meeting_records", "meeting_history_changes", "meeting_history_profiles",
    "client_archives",
    "therapist_digest_preferences",
    "session_attendance",
    "client_session_links",
    "client_booking_state",
    "therapist_absences",
    "appointment_activity",
    "recurring_pauses",
    "notification_outbox",
    "waitlist_subscriptions",
    "waitlist_offers",
    "pending_reschedules",
    "pending_recurring_operations",
    "blocked_users",
    "alembic_version",
    "clients",
    "broadcasts",
    "broadcast_recipients",
    "recurring_bookings",
    "recurring_booking_notices",
    "recurring_booking_skips",
    "sent_reminders",
}


def test_migrations_create_new_database_and_are_idempotent(tmp_path):
    database_path = tmp_path / "new.sqlite3"
    db = Database(f"sqlite:///{database_path.as_posix()}")

    db.migrate()
    db.migrate()

    assert EXPECTED_TABLES <= set(inspect(db.engine).get_table_names())
    assert current_revision(db.engine) == LATEST_REVISION


def test_migrations_adopt_legacy_database_without_losing_clients(tmp_path):
    database_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE clients (
                chat_id INTEGER PRIMARY KEY,
                name VARCHAR NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            "INSERT INTO clients (chat_id, name) VALUES (?, ?)",
            (123, "Существующий клиент"),
        )

    db = Database(f"sqlite:///{database_path.as_posix()}")
    db.migrate()

    inspector = inspect(db.engine)
    assert EXPECTED_TABLES <= set(inspector.get_table_names())
    client_columns = {
        column["name"] for column in inspector.get_columns("clients")
    }
    assert {"telegram_contact", "reminder_hours", "second_reminder_hours"} <= client_columns
    recurring_indexes = {
        index["name"]: index for index in inspector.get_indexes("recurring_bookings")
    }
    assert recurring_indexes["uq_recurring_bookings_chat_id"]["unique"] == 1

    with db.engine.connect() as connection:
        saved_client = connection.execute(
            text("SELECT chat_id, name FROM clients WHERE chat_id = 123")
        ).one()
    assert tuple(saved_client) == (123, "Существующий клиент")
    assert current_revision(db.engine) == LATEST_REVISION


def test_frequency_upgrade_preserves_old_weekly_rules_and_default_for_old_inserts(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'frequency.sqlite3').as_posix()}")
    upgrade_database(db.engine, "0009_recurring_pauses")
    with db.engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO recurring_bookings (id, chat_id, day_of_week, time) VALUES (7, 101, 0, '10:00')"
        ))
        connection.execute(text(
            "INSERT INTO recurring_booking_skips (subscription_id, target_date, created_at) "
            "VALUES (7, '2026-09-14', CURRENT_TIMESTAMP)"
        ))
    db.migrate()
    with db.engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO recurring_bookings (id, chat_id, day_of_week, time) VALUES (8, 102, 2, '18:00')"
        ))
        rows = connection.execute(text(
            "SELECT id, chat_id, day_of_week, time, interval_weeks, anchor_date, "
            "second_day_of_week, second_time FROM recurring_bookings ORDER BY id"
        )).all()
        assert [tuple(row) for row in rows] == [
            (7, 101, 0, "10:00", 1, None, None, None), (8, 102, 2, "18:00", 1, None, None, None),
        ]
        assert connection.execute(text("SELECT target_date FROM recurring_booking_skips")).scalar_one() == "2026-09-14"
    with db.engine.connect() as connection:
        command.downgrade(_make_config(connection), "0009_recurring_pauses")
    assert "interval_weeks" not in {column["name"] for column in inspect(db.engine).get_columns("recurring_bookings")}
    with db.engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM recurring_bookings")).scalar_one() == 2
    db.migrate()
    assert current_revision(db.engine) == LATEST_REVISION
    db.engine.dispose()


@pytest.mark.parametrize("interval,anchor,second_day,second_time", [
    (2, "2026-09-07", None, None), (1, "2026-09-07", 2, "18:00"),
    (1, "2026-09-07", None, None),
])
def test_frequency_downgrade_refuses_to_silently_change_schedules(tmp_path, interval, anchor, second_day, second_time):
    db = Database(f"sqlite:///{(tmp_path / 'guard.sqlite3').as_posix()}")
    db.migrate()
    with db.engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO recurring_bookings "
            "(chat_id, day_of_week, time, interval_weeks, anchor_date, second_day_of_week, second_time) "
            "VALUES (101, 0, '10:00', :interval, :anchor, :second_day, :second_time)"
        ), {"interval": interval, "anchor": anchor, "second_day": second_day, "second_time": second_time})
    with db.engine.connect() as connection, pytest.raises(RuntimeError, match="Cannot downgrade"):
        command.downgrade(_make_config(connection), "0009_recurring_pauses")
    assert current_revision(db.engine) == "0010_recurring_frequency"
    assert "second_time" in {column["name"] for column in inspect(db.engine).get_columns("recurring_bookings")}
    db.engine.dispose()
