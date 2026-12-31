"""Organizational history is bounded, private, idempotent and removable."""

import pytest

from appointment_bot import appointment_history as history
from appointment_bot.database import Database
from appointment_bot.database_models import Base, Client, AppointmentActivity
from appointment_bot.repositories import ClientRepository


@pytest.fixture
def db():
    db = Database("sqlite:///:memory:")
    Base.metadata.create_all(db.engine)
    with db.get_session() as session:
        session.add_all([Client(chat_id=101, name="Synthetic"), Client(chat_id=202, name="Other")])
        session.commit()
    yield db
    db.engine.dispose()


def test_repeated_event_version_is_recorded_once_and_another_client_is_not_visible(db):
    for owner, key in [(101, "v1"), (101, "v1"), (101, "v2"), (202, "v1")]:
        assert history.record_safely(db, owner, "booked", key, event_id="event",
                                     new_start="2030-01-01T12:00:00+03:00")
    found = history.recent(db, 101)
    assert len(found) == 2
    assert set(found[0]) == {"action", "event_id", "old_start", "new_start", "created_at"}
    assert "Synthetic" not in str(found)


def test_deleting_profile_also_removes_history_and_does_not_recreate_it(db):
    history.record_safely(db, 101, "cancelled", "v1", old_start="2030-01-01T12:00:00+03:00")
    with db.get_session() as session:
        assert ClientRepository(session).delete_all_user_data(101)
    assert not history.recent(db, 101)
    assert not history.record_safely(db, 101, "booked", "v2", new_start="2030-01-02T12:00:00+03:00")


def test_retention_hides_then_cleans_only_expired_rows(db, monkeypatch):
    clock = [1_800_000_000]
    monkeypatch.setattr(history.time, "time", lambda: clock[0])
    history.record_safely(db, 101, "booked", "old")
    clock[0] += 181 * 86400
    history.record_safely(db, 101, "booked", "new")
    assert len(history.recent(db, 101)) == 1
    assert history.cleanup(db) == 1
    with db.get_session() as session:
        assert session.query(AppointmentActivity).count() == 1


def test_invalid_history_cannot_reverse_successful_calendar_operation_or_leak_input(db, caplog):
    assert not history.record_safely(db, 101, "booked", "v1", new_start="PRIVATE_INVALID_DATE")
    assert not history.recent(db, 101)
    assert "PRIVATE_INVALID_DATE" not in caplog.text


def test_history_in_callers_transaction_rolls_back_with_it(db):
    with db.get_session() as session:
        assert history.record(session, 101, "rescheduled", "move1",
                              old_start="2030-01-01T12:00:00+03:00", new_start="2030-01-02T12:00:00+03:00")
        session.rollback()
    assert not history.recent(db, 101)
