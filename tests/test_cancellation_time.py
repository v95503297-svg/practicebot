"""Late confirmations must not rewrite already started sessions or their history."""

import asyncio
import datetime as dt
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import google_calendar_client as calendar_client, google_calendar_gateway as gateway, recurring_cancellation, services
from appointment_bot.database_models import AppointmentActivity, NotificationOutbox, PendingRecurringOperation, RecurringBookingSkip
from appointment_bot.handlers import cancellation_handlers, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService
from test_booking_lead_time import frozen_module


@pytest.fixture
def cancellation(booking_scenario, monkeypatch):
    case = booking_scenario
    event = case.calendar.add_slot("time-guard", days=2, hour=12)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    with case.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(101, start.weekday(), "12:00")
        rule_id = rule.id
    event.update(summary="Клиент записан (Synthetic)", extendedProperties={"private": {
        "telegram_chat_id": "101", "booking_origin": "recurring", "recurring_subscription_id": str(rule_id),
    }})
    case.calendar.events[event["id"]] = deepcopy(event)
    notifications = NotificationService(case.db)
    booking = services.BookingService(notifications, db=case.db)

    def set_time(now):
        monkeypatch.setattr(services, "datetime", frozen_module(now))
        monkeypatch.setattr(recurring_cancellation, "dt", frozen_module(now))

    set_time(start - dt.timedelta(seconds=1))
    return SimpleNamespace(scenario=case, event=event, start=start, set_time=set_time,
                           booking=booking, scheduler=SchedulerService(case.db, booking, notifications=notifications))


def _unchanged(case):
    assert case.scenario.calendar.events[case.event["id"]] == case.event
    assert case.scenario.calendar.writes == []
    with case.scenario.db.get_session() as session:
        for model in (RecurringBookingSkip, AppointmentActivity, NotificationOutbox):
            assert session.query(model).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0, 1, 3600, 86400])
@pytest.mark.parametrize("actor", [None, 1001])
async def test_started_and_finished_sessions_cannot_be_cancelled(cancellation, seconds, actor):
    case = cancellation
    case.set_time(case.start + dt.timedelta(seconds=seconds))
    with pytest.raises(services.gc_services.CalendarConflictError, match="началась"):
        await case.booking._cancel_appointment_unlocked(
            case.event["id"], 101, expected_etag=case.event["etag"], cancelled_by_admin=actor,
        )
    _unchanged(case)


@pytest.mark.asyncio
async def test_future_cancellation_still_records_local_occurrence_and_skip(cancellation):
    case = cancellation
    assert await case.scheduler.cancel_appointment(case.event["id"], 101, expected_etag=case.event["etag"])
    assert len(case.scenario.calendar.writes) == 1
    with case.scenario.db.get_session() as session:
        skip = session.query(RecurringBookingSkip).one()
        assert skip.target_date == case.start.date().isoformat()
        assert session.query(AppointmentActivity).count() == 1
        assert session.query(NotificationOutbox).count() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_for", ["client_lock", "calendar_read", "validation"])
async def test_session_start_is_rechecked_after_waiting(cancellation, monkeypatch, wait_for):
    case = cancellation
    started, release = asyncio.Event(), asyncio.Event()
    lock = case.booking._get_user_operation_lock(101)
    if wait_for == "validation":
        with pytest.raises(services.gc_services.CalendarConflictError):
            await case.booking._cancel_appointment_unlocked(
                case.event["id"], 101, expected_etag=case.event["etag"],
                validate_before_write=lambda: case.set_time(case.start),
            )
        _unchanged(case)
        return
    if wait_for == "client_lock":
        await lock.acquire()
    else:
        original = services.gc_services.get_event

        async def get_event(event_id):
            value = await original(event_id)
            started.set()
            await release.wait()
            return value

        monkeypatch.setattr(services.gc_services, "get_event", get_event)
    task = asyncio.create_task(case.scheduler.cancel_appointment(
        case.event["id"], 101, expected_etag=case.event["etag"],
    ))
    try:
        if wait_for == "calendar_read":
            await asyncio.wait_for(started.wait(), 2)
        else:
            await asyncio.sleep(0)
            assert not task.done()
        case.set_time(case.start)
        release.set()
        if wait_for == "client_lock":
            lock.release()
        with pytest.raises(services.gc_services.CalendarConflictError):
            await asyncio.wait_for(task, 2)
    finally:
        release.set()
        if wait_for == "client_lock" and lock.locked():
            lock.release()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    _unchanged(case)


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [None, 1001])
async def test_session_start_is_rechecked_after_token_refresh_before_http_put(cancellation, monkeypatch, actor):
    case = cancellation
    refreshing, release = asyncio.Event(), asyncio.Event()
    original = calendar_client.get_valid_token
    calls = 0

    async def token():
        nonlocal calls
        calls += 1
        if calls == 3:  # Initial selection and journal verification GETs succeeded; PUT refreshes authorization.
            refreshing.set()
            await release.wait()
        return await original()

    monkeypatch.setattr(calendar_client, "get_valid_token", token)
    task = asyncio.create_task(case.booking._cancel_appointment_unlocked(
        case.event["id"], 101, expected_etag=case.event["etag"], cancelled_by_admin=actor,
    ))
    try:
        await asyncio.wait_for(refreshing.wait(), 2)
        case.set_time(case.start)
        release.set()
        with pytest.raises(recurring_cancellation.RecurringCancellationPending):
            await asyncio.wait_for(task, 2)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [method for method, _, _ in case.scenario.calendar.requests] == ["GET", "GET"]
    assert case.scenario.calendar.events[case.event["id"]] == case.event
    assert not case.scenario.calendar.writes
    with case.scenario.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is not None
        assert session.query(RecurringBookingSkip).count() == 1
        assert not session.query(AppointmentActivity).count()
        assert not session.query(NotificationOutbox).count()
    service = recurring_cancellation.RecurringCancellationService(case.scenario.db, case.booking)
    assert not await service.resume(101)
    with case.scenario.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is None
        assert not session.query(RecurringBookingSkip).count()
        assert not session.query(AppointmentActivity).count()
        assert session.query(NotificationOutbox).filter_by(recipient_id=101).count() == 1
    assert not case.scenario.calendar.writes


@pytest.mark.asyncio
async def test_failed_pre_write_validation_does_not_send_or_verify_a_calendar_mutation(cancellation):
    case = cancellation

    def reject():
        raise services.gc_services.CalendarConflictError("synthetic rejection before HTTP")

    with pytest.raises(services.gc_services.CalendarConflictError, match="synthetic rejection"):
        await gateway.update_event(case.event["id"], {}, case.event["etag"], before_write=reject)
    assert case.scenario.calendar.requests == []
    _unchanged(case)


@pytest.mark.asyncio
async def test_bulk_cancellation_preserves_started_session_and_cancels_future_one(cancellation):
    case = cancellation
    next_event = deepcopy(case.event)
    next_event.update(id="later-session", etag='"later-version"')
    next_event["start"]["dateTime"] = (case.start + dt.timedelta(days=7)).isoformat()
    next_event["end"]["dateTime"] = (case.start + dt.timedelta(days=7, hours=1)).isoformat()
    case.scenario.calendar.events[next_event["id"]] = next_event
    case.set_time(case.start)
    result = await case.booking.cancel_appointments([case.event["id"], next_event["id"]], 101)
    assert (result.requested, result.cancelled, result.failed) == (2, 1, 1)
    assert case.scenario.calendar.events[case.event["id"]] == case.event
    assert [event_id for event_id, _ in case.scenario.calendar.writes] == [next_event["id"]]
    with case.scenario.db.get_session() as session:
        assert session.query(AppointmentActivity).one().event_id == next_event["id"]


@pytest.mark.asyncio
async def test_delayed_single_confirmation_preserves_finished_session(cancellation):
    case = cancellation
    query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(chat=SimpleNamespace(id=101)))
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=101, type="private"),
                             effective_user=SimpleNamespace(id=101))
    context = SimpleNamespace(user_data={c.UD_NAME: "Synthetic"}, bot=SimpleNamespace(send_message=AsyncMock()),
                              bot_data={"scheduler_service": case.scheduler})
    await cancellation_handlers.show_cancel_preview_for_selection(update, context, {
        "event_id": case.event["id"], "etag": case.event["etag"],
        "start_iso": case.event["start"]["dateTime"], "details": "Synthetic appointment",
    })
    token = context.user_data[c.UD_CANCEL_CONFIRM_TOKEN]
    case.set_time(case.start + dt.timedelta(days=1))
    query.data = f"cancel_one:confirm:{token}"
    assert await cancellation_handlers.handle_cancel_callback(
        update, context, booking_service=case.booking, db=case.scenario.db,
    ) is State.CHOOSING
    assert c.UD_CANCEL_CONFIRM_TOKEN not in context.user_data
    _unchanged(case)
