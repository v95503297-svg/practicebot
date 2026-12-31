"""Durable recurring journals block competing work and survive schema changes."""

import datetime as dt
import json
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import inspect, text

from appointment_bot.admin_booking import AdminBookingRejected, _snapshot
from appointment_bot.client_admin import ClientAdminRepository, ClientDeletionBusyError
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database import Database
from appointment_bot.database_schema import LATEST_REVISION
from appointment_bot.database_models import (
    Client, PendingRecurringOperation, PendingReschedule, RecurringBooking,
    RecurringBookingSkip, RecurringPause, WaitlistSubscription,
)
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.recurring_pauses import PauseRejected, RecurringPauseService
from appointment_bot.repositories import (
    ClientRepository, DatabaseOperationError, RecurringBookingRepository,
    ensure_recurring_operation_settled, has_pending_booking_operation, pending_operation_chat_ids,
)
from appointment_bot.rescheduling import RescheduleRejected, RescheduleService
from appointment_bot.scheduler_recurring import RecurringBookingScheduler
from appointment_bot.scheduler_reminders import ReminderScheduler
from appointment_bot.waitlist import WaitlistService


@pytest.fixture
def database():
    db = Database("sqlite:///:memory:")
    db.init_models()
    with db.get_session() as session:
        session.add_all([
            Client(chat_id=101, name="Synthetic", reminder_hours=3),
            Client(chat_id=202, name="Synthetic other", reminder_hours=3),
            RecurringBooking(id=7, chat_id=101, day_of_week=1, time="10:00"),
            RecurringBooking(id=8, chat_id=202, day_of_week=2, time="11:00"),
            RecurringBookingSkip(subscription_id=7, target_date="2030-01-01"),
        ])
        session.commit()
    yield db
    db.engine.dispose()


def pending(db, payload=None, *, chat_id=101, kind="replacement"):
    encoded = json.dumps({"version": 1, "chat_id": chat_id,
                          "phase": "claim" if kind == "replacement" else "intent",
                          "operation": "synthetic-owner", "reserved_intervals": []}) if payload is None else payload
    with db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=chat_id, kind=kind, payload=encoded))
        session.commit()


@pytest.mark.parametrize("payload,operation", [
    ("{", "synthetic-owner"), ("null", "synthetic-owner"), ("[]", "synthetic-owner"),
    ('{"operation": 12}', "12"), ('{"operation": ""}', ""),
    ('{"operation": "synthetic-owner"}', None), ('{"operation": "synthetic-owner"}', "other"),
])
def test_pending_guard_fails_closed_for_malformed_or_wrong_owner(database, payload, operation):
    pending(database, payload)
    with database.get_session() as session:
        with pytest.raises(DatabaseOperationError, match="регулярного"):
            ensure_recurring_operation_settled(session, 101, operation=operation)
        ensure_recurring_operation_settled(session, 202)
        assert session.get(PendingRecurringOperation, 101).payload == payload


def test_pending_predicate_covers_both_journals_even_without_profile(database):
    pending(database, chat_id=303)
    pending(database, chat_id=505)
    with database.get_session() as session:
        session.add_all([PendingReschedule(chat_id=chat_id, payload="{}") for chat_id in (404, 505)])
        session.commit()
        assert has_pending_booking_operation(session, 303)
        assert has_pending_booking_operation(session, 404)
        assert has_pending_booking_operation(session, 505)
        assert not has_pending_booking_operation(session, 202)


@pytest.mark.parametrize("transfer,kind", [
    (False, None), (True, None), (False, "cancellation"), (False, "replacement"),
    (True, "cancellation"), (True, "replacement"),
])
def test_pending_filters_and_freshness_guards_cover_empty_single_and_overlapping_journals(
        database, transfer, kind,
):
    with database.get_session() as session:
        before = {item.chat_id: item for item in RecurringBookingRepository(session).get_candidates()}
    if kind:
        pending(database, kind=kind)
    blocked = transfer or kind is not None
    expected_clients = [202] if blocked else [101, 202]
    with database.get_session() as session:
        if transfer:
            session.add(PendingReschedule(chat_id=101, payload="{}"))
        session.add_all([
            WaitlistSubscription(chat_id=chat_id, generation="synthetic", weekdays_mask=127,
                                 start_minute=0, end_minute=1440, expires_at=9999999999)
            for chat_id in (101, 202)
        ])
        session.commit()
        assert has_pending_booking_operation(session, 101) is blocked
        assert not has_pending_booking_operation(session, 202)
        members = session.query(Client.chat_id).filter(Client.chat_id.in_(pending_operation_chat_ids())).all()
        nonmembers = session.query(Client.chat_id).filter(~Client.chat_id.in_(pending_operation_chat_ids())).all()
        assert sorted(row[0] for row in members) == ([101] if blocked else [])
        assert sorted(row[0] for row in nonmembers) == expected_clients
        assert sorted(ClientRepository(session).get_users_with_reminders()) == [
            (chat_id, 3) for chat_id in expected_clients
        ]
        assert [item.chat_id for item in RecurringBookingRepository(session).get_candidates()] == expected_clients
    reminders = ReminderScheduler(database)
    assert reminders._current_delivery(101, 3, 100) == (not blocked, None)
    assert reminders._current_delivery(202, 3, 100) == (True, None)
    recurring = RecurringBookingScheduler(database, SimpleNamespace())
    assert recurring._subscription_is_current(before[101]) is (not blocked)
    assert recurring._subscription_is_current(before[202])
    now = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
    interval = (now + dt.timedelta(days=1), now + dt.timedelta(days=1, hours=1))
    waitlist = WaitlistService(database, None, None, clock=lambda: now.timestamp())
    assert [item["chat_id"] for item in waitlist._candidates()] == expected_clients
    with database.get_session() as session:
        assert waitlist._locally_allowed(session, 101, "synthetic", interval, constraints=([], [])) is (not blocked)
        assert waitlist._locally_allowed(session, 202, "synthetic", interval, constraints=([], []))


@pytest.mark.parametrize("action", ["create", "delete", "profile"])
def test_competing_repository_mutation_preserves_journal_rule_and_skips(database, action):
    pending(database)
    with database.get_session() as session:
        with pytest.raises(DatabaseOperationError):
            if action == "create":
                RecurringBookingRepository(session).create_or_update(101, 3, "13:00")
            elif action == "delete":
                RecurringBookingRepository(session).delete_by_chat_id(101)
            else:
                ClientRepository(session).delete_all_user_data(101)
    with database.get_session() as session:
        assert session.get(Client, 101)
        assert session.get(RecurringBooking, 7).time == "10:00"
        assert session.get(RecurringBookingSkip, (7, "2030-01-01"))
        assert session.get(PendingRecurringOperation, 101)


@pytest.mark.parametrize("action", ["create", "delete"])
def test_owner_can_flush_rule_change_and_rollback_it_with_journal(database, action):
    pending(database)
    with database.get_session() as session:
        repository = RecurringBookingRepository(session)
        if action == "create":
            changed = repository.create_or_update(101, 3, "13:00", operation="synthetic-owner", commit=False)
            assert changed.time == "13:00"
        else:
            assert repository.delete_by_chat_id(101, operation="synthetic-owner", commit=False)
        row = session.get(PendingRecurringOperation, 101)
        row.payload = json.dumps({"operation": "synthetic-owner", "phase": "release"})
        session.flush()
        session.rollback()
    with database.get_session() as session:
        assert session.get(RecurringBooking, 7).time == "10:00"
        assert session.get(RecurringBookingSkip, (7, "2030-01-01"))
        assert json.loads(session.get(PendingRecurringOperation, 101).payload)["phase"] == "claim"


@pytest.mark.parametrize("field,value", [("version", True), ("version", 2), ("chat_id", 202),
                                        ("chat_id", "101"), ("phase", "unknown"), ("phase", "intent")])
def test_exact_owner_token_cannot_bypass_malformed_or_cross_client_envelope(database, field, value):
    payload = {"version": 1, "chat_id": 101, "phase": "claim", "operation": "synthetic-owner"}
    payload[field] = value
    pending(database, json.dumps(payload))
    with database.get_session() as session, pytest.raises(DatabaseOperationError):
        ensure_recurring_operation_settled(session, 101, operation="synthetic-owner")


@pytest.mark.parametrize("overlap", [False, True])
def test_orphan_cleanup_preserves_rule_with_pending_calendar_work(database, overlap):
    pending(database, chat_id=303)
    with database.get_session() as session:
        if overlap:
            session.add(PendingReschedule(chat_id=303, payload="{}"))
        session.add(RecurringBooking(id=9, chat_id=303, day_of_week=1, time="09:00"))
        session.commit()
        assert RecurringBookingRepository(session).delete_orphans() == []
        assert session.get(RecurringBooking, 9)


def test_pending_blocks_admin_deletion_pause_transfer_and_admin_booking(database, monkeypatch):
    pending(database)
    monkeypatch.setattr(settings, "ADMIN_IDS", [909])
    with database.get_session() as session:
        with pytest.raises(ClientDeletionBusyError):
            ClientAdminRepository(session).ensure_idle_broadcasts()
        with pytest.raises(PauseRejected):
            RecurringPauseService._rule(session, 101)
        with pytest.raises(RescheduleRejected):
            RescheduleService._ensure_pause_settled(session, 101)
        with pytest.raises(AdminBookingRejected):
            _snapshot(session, 909, 101)


def test_pause_recovery_defers_to_recurring_journal(database):
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    pending(database)
    with database.get_session() as session:
        session.add(RecurringPause(
            chat_id=101, rule_id=7, rule_day=1, rule_time="10:00", from_on=today.isoformat(),
            resume_on=(today + dt.timedelta(days=7)).isoformat(), operation="pause-owner", phase="releasing",
            payload=json.dumps({"targets": []}),
        ))
        session.commit()
    assert RecurringPauseService(database, SimpleNamespace())._snapshot(101, "pause-owner")["deferred"]


def test_waitlist_excludes_pending_client_and_reserves_inflight_interval_for_everyone(database):
    interval = {"start": {"dateTime": "2030-01-03T12:00:00+03:00"},
                "end": {"dateTime": "2030-01-03T13:00:00+03:00"}}
    pending(database, json.dumps({"operation": "synthetic-owner", "reserved_intervals": [interval]}))
    with database.get_session() as session:
        for chat_id in (101, 202):
            session.add(WaitlistSubscription(chat_id=chat_id, generation="synthetic", weekdays_mask=127,
                                             start_minute=0, end_minute=1440, expires_at=9999999999))
        session.commit()
        constraints = WaitlistService._constraints(session)
        target = tuple(dt.datetime.fromisoformat(interval[key]["dateTime"]) for key in ("start", "end"))
        assert WaitlistService._excluded(target, constraints, 202)
    waitlist = WaitlistService(database, None, None, clock=lambda: 1)
    assert [item["chat_id"] for item in waitlist._candidates()] == [202]


@pytest.mark.parametrize("payload", ["{", "[]", "{}", '{"reserved_intervals": null}',
                                     '{"reserved_intervals": [{"start": {}, "end": {}}]}'])
def test_malformed_pending_reservations_make_waitlist_fail_closed(database, payload):
    pending(database, payload)
    with database.get_session() as session:
        assert WaitlistService._constraints(session) is None


def test_migration_preserves_old_transfer_and_refuses_nonempty_journal_downgrade(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'journal.sqlite3').as_posix()}")
    try:
        upgrade_database(db.engine, "0018_query_indexes")
        with db.engine.begin() as connection:
            connection.execute(text("INSERT INTO pending_reschedules(chat_id,payload) VALUES(101,'{}')"))
        assert upgrade_database(db.engine) == LATEST_REVISION
        pending(db)
        with db.engine.connect() as connection, pytest.raises(RuntimeError, match="recurring operations"):
            command.downgrade(_make_config(connection), "0018_query_indexes")
        # The empty history migration can downgrade; the older recurring
        # journal migration then refuses to remove its still-pending operation.
        assert current_revision(db.engine) == "0020_reminder_occurrences"
        with db.get_session() as session:
            assert session.get(PendingReschedule, 101).payload == "{}"
            session.delete(session.get(PendingRecurringOperation, 101))
            session.commit()
        with db.engine.connect() as connection:
            command.downgrade(_make_config(connection), "0018_query_indexes")
        assert "pending_recurring_operations" not in inspect(db.engine).get_table_names()
        assert current_revision(db.engine) == "0018_query_indexes"
    finally:
        db.engine.dispose()
