"""Meeting identity survives real booking protocols; Calendar is HTTP-faked."""

import asyncio
import datetime as dt
from copy import deepcopy

import pytest
from scenario_support import seed_completed_meeting
from sqlalchemy.exc import SQLAlchemyError

from appointment_bot import google_calendar_services as calendar, meeting_history
from appointment_bot.database_models import MeetingHistoryChange, MeetingRecord
from appointment_bot.recurring_pauses import RecurringPauseService
from appointment_bot.recurring_cancellation import RecurringCancellationPending
from appointment_bot.recurring_replacement import RecurringRuleReplacementService
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.services import BookingService


def records(db, chat_id=101):
    with db.get_session() as session:
        return [{key: getattr(row, key) for key in (
            "meeting_id", "event_id", "state", "recurring", "reason", "actor",
        )} for row in session.query(MeetingRecord).filter_by(chat_id=chat_id).all()]


def changes(db, chat_id=101):
    with db.get_session() as session:
        return [{key: getattr(row, key) for key in (
            "operation_id", "meeting_id", "action", "phase", "actor", "actor_id", "reason",
        )} for row in session.query(MeetingHistoryChange).filter_by(chat_id=chat_id).all()]


async def book(case, event_id, days=2, chat_id=101, **kwargs):
    if event_id not in case.calendar.events:
        case.calendar.add_slot(event_id, days=days)
    return await BookingService(db=case.db)._book_appointment_unlocked(
        chat_id, "Synthetic", None, case.calendar.slot(event_id), **kwargs,
    )


@pytest.mark.asyncio
async def test_booking_intent_precedes_http_and_failure_before_intent_never_writes(booking_scenario, monkeypatch):
    case = booking_scenario

    async def check(event_id, body):
        intent, = changes(case.db)
        assert intent["phase"] == "pending"
        assert body["extendedProperties"]["private"]["meeting_history_operation"] == intent["operation_id"]

    case.calendar.before_write = check
    assert await book(case, "one")
    assert changes(case.db)[0]["phase"] == "applied"
    monkeypatch.setattr(meeting_history, "prepare", lambda *a, **kw: (_ for _ in ()).throw(SQLAlchemyError("synthetic")))
    with pytest.raises(SQLAlchemyError):
        await book(case, "two", days=3, chat_id=202)
    assert [identity for identity, _ in case.calendar.writes] == ["one"]


@pytest.mark.asyncio
async def test_repeated_transfers_remain_one_meeting_and_keep_recurring_origin(booking_scenario):
    case = booking_scenario
    assert await book(case, "one", recurring_subscription_id=17)
    original_id = records(case.db)[0]["meeting_id"]
    case.calendar.add_slot("two", days=3)
    case.calendar.add_slot("three", days=4)
    for before, after in (("one", "two"), ("two", "three")):
        result = await case.reschedule.start(101, deepcopy(case.calendar.events[before]), case.calendar.slot(after))
        assert result.status == "success"
    meeting, = records(case.db)
    assert meeting["meeting_id"] == original_id
    assert meeting["event_id"] == "three"
    assert meeting["recurring"] == 1
    assert sorted(item["action"] for item in changes(case.db)) == ["booked", "rescheduled", "rescheduled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "заболел", "Другой план\nна этот день"])
async def test_cancellation_keeps_reason_and_reused_slot_is_a_new_meeting(booking_scenario, reason):
    case = booking_scenario
    service = BookingService(db=case.db)
    assert await book(case, "one")
    original_id = records(case.db)[0]["meeting_id"]
    assert await service.cancel_appointment("one", 101, cancellation_reason=reason)
    meeting, = records(case.db)
    assert meeting["state"] == "cancelled"
    assert meeting["reason"] == (" ".join(reason.split()) if reason else None)
    assert await book(case, "one")
    all_records = records(case.db)
    assert len(all_records) == 2
    assert len({item["meeting_id"] for item in all_records}) == 2
    assert next(item for item in all_records if item["meeting_id"] == original_id)["state"] == "cancelled"


@pytest.mark.asyncio
async def test_confirmed_calendar_booking_survives_history_failure_and_cancel_keeps_identity(booking_scenario, monkeypatch):
    case = booking_scenario
    original_finish = meeting_history.finish
    monkeypatch.setattr(meeting_history, "finish", lambda *a, **kw: (_ for _ in ()).throw(SQLAlchemyError("synthetic")))
    assert await book(case, "one")
    assert len(case.calendar.writes) == 1
    assert changes(case.db)[0]["phase"] == "pending"
    monkeypatch.setattr(meeting_history, "finish", original_finish)
    assert await BookingService(db=case.db).cancel_appointment("one", 101, cancellation_reason="отпуск")
    meeting, = records(case.db)
    assert meeting["state"] == "cancelled"
    assert all(item["phase"] == "applied" for item in changes(case.db))
    assert len({item["meeting_id"] for item in changes(case.db)}) == 1
    assert len(case.calendar.writes) == 2


@pytest.mark.asyncio
async def test_pending_cancel_is_reconciled_before_another_client_reuses_slot(booking_scenario, monkeypatch):
    case = booking_scenario
    assert await book(case, "one")
    original_finish = meeting_history.finish
    monkeypatch.setattr(meeting_history, "finish", lambda *a, **kw: (_ for _ in ()).throw(SQLAlchemyError("synthetic")))
    assert await BookingService(db=case.db).cancel_appointment("one", 101, cancellation_reason="заболел")
    monkeypatch.setattr(meeting_history, "finish", original_finish)
    assert await book(case, "one", chat_id=202)
    assert records(case.db)[0]["state"] == "cancelled"
    assert records(case.db, 202)[0]["state"] == "scheduled"
    assert all(item["phase"] == "applied" for item in changes(case.db))
    assert len(case.calendar.writes) == 3


@pytest.mark.asyncio
async def test_admin_booking_and_cancellation_keep_therapist_actor(booking_scenario):
    case = booking_scenario
    assert await book(case, "one", booked_by_admin=1001)
    assert await BookingService(db=case.db)._cancel_appointment_unlocked("one", 101, cancelled_by_admin=1001)
    assert {item["actor"] for item in changes(case.db)} == {"therapist"}
    assert {item["actor_id"] for item in changes(case.db)} == {1001}


@pytest.mark.asyncio
async def test_pause_recovers_confirmed_release_without_duplicate_put_or_lost_reason(booking_scenario):
    case = booking_scenario
    event = case.calendar.add_slot("one", days=2)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    with case.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(101, start.weekday(), "12:00")
        rule_id = rule.id
    assert await book(case, "one", recurring_subscription_id=rule_id)
    pause = RecurringPauseService(case.db, BookingService(db=case.db))
    preview = await pause.preview(101, start.date() + dt.timedelta(days=3))
    case.calendar.interrupt_after_write_id = "one"
    with pytest.raises(asyncio.CancelledError):
        await pause.apply(101, preview)
    case.calendar.interrupt_after_write_id = None
    state = pause.status(101)
    recovered = await pause.retry(101, state["operation"])
    assert recovered["cancelled"] == 1
    assert recovered["already_absent"] == 0
    meeting, = records(case.db)
    assert meeting["state"] == "cancelled"
    assert meeting["reason"] == "Перерыв в регулярных встречах"
    assert len(case.calendar.writes) == 2


@pytest.mark.asyncio
async def test_rule_replacement_records_new_meeting_and_old_cancellation(booking_scenario):
    seed_completed_meeting(booking_scenario)
    case = booking_scenario
    old = case.calendar.add_slot("old", days=2)
    old_start = dt.datetime.fromisoformat(old["start"]["dateTime"])
    with case.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(101, old_start.weekday(), "12:00")
        rule_id = rule.id
    assert await book(case, "old", recurring_subscription_id=rule_id)
    case.calendar.add_slot("new", days=3)
    new_start = dt.datetime.fromisoformat(case.calendar.events["new"]["start"]["dateTime"])
    result = await RecurringRuleReplacementService(case.db, BookingService(db=case.db)).start(
        101, new_start.weekday(), "12:00", "Synthetic", None, case.calendar.slot("new"),
    )
    assert result.status == "success"
    old_meeting, = [item for item in records(case.db) if item["event_id"] == "old"]
    new_meeting, = [item for item in records(case.db) if item["event_id"] == "new"]
    assert old_meeting["state"] == "cancelled"
    assert old_meeting["reason"] == "Изменение регулярного расписания"
    assert new_meeting["state"] == "scheduled"
    assert new_meeting["recurring"] == 1
    assert new_meeting["meeting_id"] != old_meeting["meeting_id"]


@pytest.mark.asyncio
async def test_transfer_history_commit_failure_recovers_without_repeating_calendar(booking_scenario, monkeypatch):
    case = booking_scenario
    assert await book(case, "one")
    case.calendar.add_slot("two", days=3)
    original = meeting_history.finish
    monkeypatch.setattr(meeting_history, "finish", lambda *a, **kw: (_ for _ in ()).throw(SQLAlchemyError("synthetic")))
    with pytest.raises(SQLAlchemyError):
        await case.reschedule.start(101, deepcopy(case.calendar.events["one"]), case.calendar.slot("two"))
    assert [event_id for event_id, _ in case.calendar.writes] == ["one", "two", "one"]
    assert case.reschedule.pending(101) is not None
    monkeypatch.setattr(meeting_history, "finish", original)
    assert (await case.reschedule.resume(101)).status == "success"
    assert len(case.calendar.writes) == 3
    meeting, = records(case.db)
    assert meeting["event_id"] == "two"
    assert len(changes(case.db)) == 2


@pytest.mark.asyncio
async def test_recurring_cancel_history_failure_keeps_intent_then_finishes_once(booking_scenario, monkeypatch):
    case = booking_scenario
    event = case.calendar.add_slot("one", days=2)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    with case.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(101, start.weekday(), "12:00")
        rule_id = rule.id
    service = BookingService(db=case.db)
    assert await book(case, "one", recurring_subscription_id=rule_id)
    original = meeting_history.finish
    monkeypatch.setattr(meeting_history, "finish", lambda *a, **kw: (_ for _ in ()).throw(SQLAlchemyError("synthetic")))
    with pytest.raises(RecurringCancellationPending):
        await service.cancel_appointment("one", 101, cancellation_reason="Свой вариант")
    assert len(case.calendar.writes) == 2
    monkeypatch.setattr(meeting_history, "finish", original)
    from appointment_bot.recurring_cancellation import RecurringCancellationService
    assert await RecurringCancellationService(case.db, service).resume(101)
    meeting, = records(case.db)
    assert meeting["state"] == "cancelled" and meeting["reason"] == "Свой вариант"
    assert len(case.calendar.writes) == 2


@pytest.mark.asyncio
async def test_rejected_transfer_does_not_add_phantom_meeting_or_confirm_change(booking_scenario, monkeypatch):
    case = booking_scenario
    assert await book(case, "one")
    case.calendar.add_slot("two", days=3)
    original_update = calendar.update_event

    async def reject_target(event_id, *args, **kwargs):
        if event_id == "two":
            case.calendar.events["two"]["etag"] = '"external-change"'
            raise calendar.CalendarConflictError("synthetic")
        return await original_update(event_id, *args, **kwargs)

    monkeypatch.setattr(calendar, "update_event", reject_target)
    assert (await case.reschedule.start(101, deepcopy(case.calendar.events["one"]), case.calendar.slot("two"))).status == "pending"
    assert (await case.reschedule.resume(101)).status == "unchanged"
    meeting, = records(case.db)
    assert meeting["state"] == "scheduled" and meeting["event_id"] == "one"
    transfer, = [item for item in changes(case.db) if item["action"] == "rescheduled"]
    assert transfer["phase"] == "aborted"
    assert len(case.calendar.writes) == 1


@pytest.mark.asyncio
async def test_durable_cancellation_fact_survives_other_client_reuse_before_journal_finishes(booking_scenario, monkeypatch):
    case = booking_scenario
    event = case.calendar.add_slot("one", days=2)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    with case.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(101, start.weekday(), "12:00")
        rule_id = rule.id
    service = BookingService(db=case.db)
    assert await book(case, "one", recurring_subscription_id=rule_id)
    original = meeting_history.finish
    monkeypatch.setattr(meeting_history, "finish", lambda *a, **kw: (_ for _ in ()).throw(SQLAlchemyError("synthetic")))
    with pytest.raises(RecurringCancellationPending):
        await service.cancel_appointment("one", 101, cancellation_reason="отпуск")
    monkeypatch.setattr(meeting_history, "finish", original)
    assert await book(case, "one", chat_id=202)
    meeting, = records(case.db)
    assert meeting["state"] == "cancelled" and meeting["reason"] == "отпуск"
    assert all(item["phase"] == "applied" for item in changes(case.db))
    assert records(case.db, 202)[0]["state"] == "scheduled"
    assert len(case.calendar.writes) == 3
