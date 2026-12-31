"""Offline interruption scenarios for cancellation + recurring skip + outbox."""

import asyncio
import datetime as dt
import json
from copy import deepcopy

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from appointment_bot import google_calendar_services as calendar
from appointment_bot.database_models import AppointmentActivity, NotificationOutbox, PendingRecurringOperation, RecurringBookingSkip
from appointment_bot.notifications import NotificationService
from appointment_bot.recurring_cancellation import RecurringCancellationService, RecurringCancellationPending
from appointment_bot.repositories import DatabaseOperationError, RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService


def seed(case, *, origin="recurring", frequency="weekly", existing_skip=False):
    event = case.calendar.add_slot("appointment", days=3)
    date = dt.datetime.fromisoformat(event["start"]["dateTime"]).date()
    with case.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(
            101, date.weekday(), "12:00", interval_weeks=2 if frequency == "fortnightly" else 1,
            anchor_date=date.isoformat() if frequency != "weekly" else None,
            second_day_of_week=(date.weekday() + 2) % 7 if frequency == "twice" else None,
            second_time="16:00" if frequency == "twice" else None,
        )
        subscription_id = rule.id
        if existing_skip:
            session.add(RecurringBookingSkip(subscription_id=rule.id, target_date=date.isoformat()))
            session.commit()
    case.calendar.events[event["id"]].update(
        summary="Клиент записан (Scenario Client One)", colorId="4",
        extendedProperties={"private": {"telegram_chat_id": "101", "booking_origin": origin,
                                       "recurring_subscription_id": str(subscription_id)}},
    )
    case.booking.notifications = NotificationService(case.db)
    return deepcopy(case.calendar.events[event["id"]]), (subscription_id, date.isoformat())


def assert_finished(case, skip_key):
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is None
        assert session.get(RecurringBookingSkip, skip_key) is not None
        assert session.query(AppointmentActivity).filter_by(action="cancelled").count() == 1
        assert session.query(NotificationOutbox).filter_by(kind="cancellation").count() == 2
    assert case.calendar.events["appointment"]["summary"] == case.calendar.free_summary


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["manual", "recurring"])
@pytest.mark.parametrize("frequency", ["weekly", "fortnightly", "twice"])
async def test_cancel_persists_skip_before_calendar_and_does_not_recreate(booking_scenario, origin, frequency):
    case = booking_scenario
    source, skip_key = seed(case, origin=origin, frequency=frequency)

    async def before_write(identity, body):
        with case.db.get_session() as session:
            assert session.get(PendingRecurringOperation, 101) is not None
            assert session.get(RecurringBookingSkip, skip_key) is not None
            assert session.query(NotificationOutbox).count() == 0

    case.calendar.before_write = before_write
    assert await case.recurring.cancel_appointment(source["id"], 101, expected_etag=source["etag"], cancellation_reason="заболел")
    assert_finished(case, skip_key)
    case.calendar.before_write = None
    await case.recurring.process_recurring_bookings(case.context)
    assert len(case.calendar.writes) == 1
    with case.db.get_session() as session:
        assert "заболел" in session.query(NotificationOutbox).filter_by(recipient_id=1001, kind="cancellation").one().text


@pytest.mark.asyncio
async def test_process_interruption_after_calendar_write_recovers_once(booking_scenario):
    case = booking_scenario
    source, skip_key = seed(case)
    case.calendar.interrupt_after_write_id = source["id"]
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101)
    with case.db.get_session() as session:
        assert session.get(RecurringBookingSkip, skip_key) is not None
        assert session.query(NotificationOutbox).count() == 0
    await case.recurring.process_recurring_bookings(case.context)
    assert len(case.calendar.writes) == 1
    assert await RecurringCancellationService(case.db, case.booking).resume(101)
    assert await RecurringCancellationService(case.db, case.booking).resume(101) is None
    assert_finished(case, skip_key)
    assert len(case.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["intent", "release", "finish"])
async def test_database_failure_leaves_safe_durable_state(booking_scenario, monkeypatch, phase):
    case = booking_scenario
    source, skip_key = seed(case)
    original_commit = Session.commit
    target = {"intent": 1, "release": 2, "finish": 3}[phase]
    calls = 0

    def fail(session):
        nonlocal calls
        calls += 1
        if calls == target:
            raise OperationalError("synthetic commit", {}, RuntimeError("disk unavailable"))
        return original_commit(session)

    monkeypatch.setattr(Session, "commit", fail)
    with pytest.raises(OperationalError if phase == "intent" else RecurringCancellationPending):
        await case.recurring.cancel_appointment(source["id"], 101)
    monkeypatch.setattr(Session, "commit", original_commit)
    if phase == "intent":
        assert not case.calendar.writes
        with case.db.get_session() as session:
            assert session.get(PendingRecurringOperation, 101) is None
            assert session.get(RecurringBookingSkip, skip_key) is None
    else:
        assert len(case.calendar.writes) == (1 if phase == "finish" else 0)
        with case.db.get_session() as session:
            assert session.get(PendingRecurringOperation, 101) is not None
            assert session.get(RecurringBookingSkip, skip_key) is not None
            assert session.query(NotificationOutbox).count() == 0
        assert await RecurringCancellationService(case.db, case.booking).resume(101)
        assert_finished(case, skip_key)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_skip", [False, True])
async def test_interruption_before_put_and_changed_source_undoes_only_own_skip(booking_scenario, monkeypatch, existing_skip):
    case = booking_scenario
    source, skip_key = seed(case, existing_skip=existing_skip)
    original_resume = RecurringCancellationService.resume

    async def interrupt(*args):
        raise asyncio.CancelledError()

    monkeypatch.setattr(RecurringCancellationService, "resume", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101)
    monkeypatch.setattr(RecurringCancellationService, "resume", original_resume)
    case.calendar.events[source["id"]]["description"] = "Changed outside the bot"
    assert not await RecurringCancellationService(case.db, case.booking).resume(101)
    assert not case.calendar.writes
    with case.db.get_session() as session:
        assert (session.get(RecurringBookingSkip, skip_key) is not None) == existing_skip
        assert session.get(PendingRecurringOperation, 101) is None
        assert "не удалось подтвердить" in session.query(NotificationOutbox).filter_by(recipient_id=101).one().text


@pytest.mark.asyncio
async def test_uncertain_release_keeps_rule_and_skip_then_retries(booking_scenario, monkeypatch):
    case = booking_scenario
    source, skip_key = seed(case)
    original_update = calendar.update_event

    async def uncertain(*args, **kwargs):
        raise calendar.CalendarServiceError("Unknown network outcome")

    monkeypatch.setattr(calendar, "update_event", uncertain)
    with pytest.raises(RecurringCancellationPending):
        await case.recurring.cancel_appointment(source["id"], 101)
    assert case.calendar.events[source["id"]] == source
    with case.db.get_session() as session:
        assert session.get(RecurringBookingSkip, skip_key) is not None
        with pytest.raises(DatabaseOperationError):
            RecurringBookingRepository(session).delete_by_chat_id(101)
    monkeypatch.setattr(calendar, "update_event", original_update)
    assert await RecurringCancellationService(case.db, case.booking).resume(101)
    assert_finished(case, skip_key)


@pytest.mark.asyncio
async def test_changed_event_after_uncertain_write_requires_review_without_overwrite(booking_scenario):
    case = booking_scenario
    source, skip_key = seed(case)
    case.calendar.interrupt_after_write_id = source["id"]
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101)
    case.calendar.events[source["id"]]["summary"] = "External appointment"
    expected = deepcopy(case.calendar.events[source["id"]])
    for _ in range(2):
        with pytest.raises(RecurringCancellationPending):
            await RecurringCancellationService(case.db, case.booking).resume(101)
    assert case.calendar.events[source["id"]] == expected
    assert len(case.calendar.writes) == 1
    with case.db.get_session() as session:
        assert json.loads(session.get(PendingRecurringOperation, 101).payload)["phase"] == "review"
        assert session.get(RecurringBookingSkip, skip_key) is not None
        assert session.query(NotificationOutbox).filter_by(kind="recurring-cancel").count() == 2


@pytest.mark.asyncio
async def test_corrupt_cross_client_journal_never_writes(booking_scenario):
    case = booking_scenario
    source, _ = seed(case)
    case.calendar.interrupt_after_write_id = source["id"]
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101)
    with case.db.get_session() as session:
        row = session.get(PendingRecurringOperation, 101)
        data = json.loads(row.payload)
        data["chat_id"] = 202
        row.payload = json.dumps(data)
        session.commit()
    with pytest.raises(DatabaseOperationError):
        await RecurringCancellationService(case.db, case.booking).resume(101)
    assert len(case.calendar.writes) == 1


@pytest.mark.asyncio
async def test_administrative_cancellation_uses_same_durable_protocol(booking_scenario):
    case = booking_scenario
    source, skip_key = seed(case)
    scheduler = SchedulerService(case.db, case.booking, notifications=case.booking.notifications)
    expected = dict(chat_id=101, name="Scenario Client One", telegram_contact="@scenario_one", reminder_hours=3)
    result = await scheduler.admin_cancel_appointment(1001, 101, expected, source)
    assert result["cancelled"]
    assert_finished(case, skip_key)
    with case.db.get_session() as session:
        assert "отменена терапевтом" in session.query(NotificationOutbox).filter_by(recipient_id=101).one().text


@pytest.mark.asyncio
async def test_scheduler_recovers_after_process_restart(booking_scenario):
    case = booking_scenario
    source, skip_key = seed(case)
    case.calendar.interrupt_after_write_id = source["id"]
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101)
    scheduler = SchedulerService(case.db, case.booking, notifications=case.booking.notifications)
    await scheduler.recover_recurring_operations(case.context)
    assert_finished(case, skip_key)
    assert len(case.calendar.writes) == 1


@pytest.mark.asyncio
async def test_one_broken_recovery_does_not_starve_other_clients(booking_scenario, monkeypatch):
    case = booking_scenario
    source, skip_key = seed(case)
    case.calendar.interrupt_after_write_id = source["id"]
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101)
    with case.db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=100, kind="replacement", payload="{}"))
        session.commit()
    scheduler = SchedulerService(case.db, case.booking, notifications=case.booking.notifications)

    async def unexpected(chat_id):
        raise KeyError("Malformed independent journal")

    monkeypatch.setattr(scheduler._recurring.replacements, "resume", unexpected)
    await scheduler.recover_recurring_operations(case.context)
    assert_finished(case, skip_key)
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 100) is not None


@pytest.mark.asyncio
async def test_recovery_rotates_bounded_batches_and_obeys_global_lock(booking_scenario, monkeypatch):
    case = booking_scenario
    with case.db.get_session() as session:
        session.add_all(PendingRecurringOperation(chat_id=identity, kind="cancellation", payload="{}") for identity in range(1, 26))
        session.commit()
    scheduler = SchedulerService(case.db, case.booking)
    visited = []

    async def pending(chat_id):
        assert scheduler._client_data_lock.locked()
        assert scheduler._recurring._processing_lock.locked()
        assert case.booking._get_user_operation_lock(chat_id).locked()
        visited.append(chat_id)
        raise DatabaseOperationError("Not ready yet")

    monkeypatch.setattr(scheduler.recurring_cancellations, "resume", pending)
    scheduler._active_client_operations = 1
    await scheduler.recover_recurring_operations(case.context)
    assert not visited
    scheduler._active_client_operations = 0
    async with scheduler._client_data_lock:
        await scheduler.recover_recurring_operations(case.context)
    assert not visited
    for _ in range(3):
        previous = len(visited)
        await scheduler.recover_recurring_operations(case.context)
        assert len(visited) - previous == 10
    assert visited[:25] == list(range(1, 26))
