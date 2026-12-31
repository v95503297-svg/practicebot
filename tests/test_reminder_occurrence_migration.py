"""The explicit reminder migration preserves receipts and client opt-outs."""

import pytest
from alembic import command
from sqlalchemy import create_engine

from appointment_bot.migrations import _make_config, current_revision, upgrade_database


BASE = "0019_recurring_operations"
TARGET = "0020_reminder_occurrences"


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'receipts.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients(chat_id,name,reminder_hours,second_reminder_hours) VALUES(101,'Synthetic',NULL,24)")
        connection.exec_driver_sql("INSERT INTO sent_reminders(event_id,chat_id,reminder_hours,sent_at) VALUES('old',101,0.25,'2026-09-13 10:00:00')")
    yield engine
    engine.dispose()


def test_upgrade_is_additive_idempotent_and_preserves_receipts_and_opt_out(legacy):
    assert upgrade_database(legacy, TARGET) == TARGET
    assert upgrade_database(legacy, TARGET) == TARGET
    with legacy.connect() as connection:
        assert tuple(connection.exec_driver_sql("SELECT reminder_hours,second_reminder_hours FROM clients").one()) == (None,24)
        assert tuple(connection.exec_driver_sql("SELECT event_id,chat_id,reminder_hours,sent_at,occurrence_start FROM sent_reminders").one()) == (
            "old",101,.25,"2026-09-13 10:00:00",None,
        )


def test_downgrade_preserves_legacy_receipts(legacy):
    upgrade_database(legacy, TARGET)
    with legacy.connect() as connection:
        command.downgrade(_make_config(connection), BASE)
    assert current_revision(legacy) == BASE
    with legacy.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM sent_reminders").scalar() == 1


def test_downgrade_rejects_loss_of_bound_start(legacy):
    upgrade_database(legacy, TARGET)
    with legacy.begin() as connection:
        connection.exec_driver_sql("UPDATE sent_reminders SET occurrence_start='2026-09-13T07:15:00.000000+00:00'")
    with legacy.connect() as connection, pytest.raises(RuntimeError, match="occurrence-bound"):
        command.downgrade(_make_config(connection), BASE)
    assert current_revision(legacy) == TARGET
    with legacy.connect() as connection:
        assert connection.exec_driver_sql("SELECT occurrence_start FROM sent_reminders").scalar()
