"""Recovery/history races run real services with isolated SQLite and fake HTTP."""

import asyncio
import datetime as dt
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import google_calendar_services as calendar, meeting_history
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database_models import MeetingHistoryChange, MeetingRecord
from appointment_bot.recurring_replacement import RecurringRuleReplacementService
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingLimitReachedError, AppointmentOwnershipError, BookingService


def _records(db):
    with db.get_session() as session:
        return [{key: getattr(row, key) for key in (
            "meeting_id", "event_id", "state", "reason", "recurring",
        )} for row in session.query(MeetingRecord).filter_by(chat_id=101).all()]


def _changes(db, action):
    with db.get_session() as session:
        return [{key: getattr(row, key) for key in (
            "operation_id", "meeting_id", "phase", "reason",
        )} for row in session.query(MeetingHistoryChange).filter_by(
            chat_id=101, action=action,
        ).all()]


def _put_count(case):
    return sum(method == "PUT" for method, _, _ in case.calendar.requests)


def _allow_legacy_import(db):
    # Existing profiles explicitly receive this permission in migration 0021.
    with db.get_session() as session:
        profile = meeting_history.ensure_profile(session, 101, legacy_import_allowed=True)
        profile.legacy_import_allowed = 1
        session.commit()


def _only_card(db, *, event_id, meeting_id=None, recurring=False):
    row, = [item for item in _records(db) if item["event_id"] != "past-session"]
    assert row["event_id"] == event_id
    if meeting_id is not None:
        assert row["meeting_id"] == meeting_id
    assert bool(row["recurring"]) is recurring
    page = meeting_history.list_meetings(
        db, 101, now=dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(days=7),
    )
    card, = [item for item in page.items if item.event_id != 'past-session']
    assert card.meeting_id == row["meeting_id"]
    assert card.event_id == event_id
    assert not page.has_more
    return row


async def _safe_refresh(db):
    try:
        result = await meeting_history.refresh(db, 101, dt.datetime.now(DEFAULT_TIMEZONE))
    except meeting_history.HistoryUnavailable:
        # A durable journal may deliberately make the whole snapshot unavailable.
        return
    assert result.imported == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "retry_reason"), [
    ("booked", None),
    ("cancelled", "Synthetic first reason"),
    ("cancelled", "Synthetic changed reason"),
], ids=["book", "cancel-same-reason", "cancel-changed-reason"])
async def test_no_put_failure_can_retry_after_worker_without_duplicate_history(
        booking_scenario, monkeypatch, action, retry_reason):
    case = booking_scenario
    service = BookingService(db=case.db)
    case.calendar.add_slot("same-etag", days=2)
    if action == "cancelled":
        assert await service.book_appointment(101, "Synthetic", None, case.calendar.slot("same-etag"))
    original_event = deepcopy(case.calendar.events["same-etag"])
    original_writes = deepcopy(case.calendar.writes)
    original_puts = _put_count(case)

    async def attempt(reason):
        if action == "booked":
            return await service.book_appointment(101, "Synthetic", None, case.calendar.slot("same-etag"))
        return await service.cancel_appointment("same-etag", 101, cancellation_reason=reason)

    update = calendar.update_event
    unavailable = AsyncMock(side_effect=calendar.CalendarServiceError("Synthetic pre-write outage"))
    monkeypatch.setattr(calendar, "update_event", unavailable)
    with pytest.raises(calendar.CalendarServiceError):
        await attempt("Synthetic first reason")
    unavailable.assert_awaited_once()
    monkeypatch.setattr(calendar, "update_event", update)
    failed, = _changes(case.db, action)
    assert failed["phase"] == "pending"
    assert case.calendar.events["same-etag"] == original_event
    assert case.calendar.writes == original_writes
    assert _put_count(case) == original_puts

    await SchedulerService(case.db, service)._recover_meeting_history()
    recovered, = _changes(case.db, action)
    assert recovered["phase"] == "aborted"
    assert case.calendar.events["same-etag"] == original_event
    assert _put_count(case) == original_puts

    assert await attempt(retry_reason)
    assert _put_count(case) == original_puts + 1
    assert len(case.calendar.writes) == len(original_writes) + 1
    row = _only_card(case.db, event_id="same-etag", meeting_id=failed["meeting_id"])
    assert row["state"] == ("scheduled" if action == "booked" else "cancelled")
    assert row["reason"] == retry_reason
    changes = _changes(case.db, action)
    applied, = [change for change in changes if change["phase"] == "applied"]
    assert applied["meeting_id"] == row["meeting_id"]
    assert applied["reason"] == retry_reason
    assert not any(change["phase"] == "pending" for change in changes)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["booked", "cancelled"])
async def test_worker_confirms_interrupted_put_and_retry_never_replays_it(booking_scenario, action):
    case = booking_scenario
    service = BookingService(db=case.db)
    case.calendar.add_slot("confirmed", days=2)
    if action == "cancelled":
        assert await service.book_appointment(101, "Synthetic", None, case.calendar.slot("confirmed"))
    selected_slot = case.calendar.slot("confirmed")

    async def attempt():
        if action == "booked":
            return await service.book_appointment(101, "Synthetic", None, selected_slot)
        return await service.cancel_appointment("confirmed", 101, cancellation_reason="Synthetic reason")

    case.calendar.interrupt_after_write_id = "confirmed"
    with pytest.raises(asyncio.CancelledError):
        await attempt()
    pending, = _changes(case.db, action)
    assert pending["phase"] == "pending"
    confirmed_event = deepcopy(case.calendar.events["confirmed"])
    confirmed_writes = deepcopy(case.calendar.writes)
    confirmed_puts = _put_count(case)

    await SchedulerService(case.db, service)._recover_meeting_history()
    applied, = _changes(case.db, action)
    assert applied["phase"] == "applied"
    assert applied["operation_id"] == pending["operation_id"]
    assert case.calendar.events["confirmed"] == confirmed_event
    assert _put_count(case) == confirmed_puts
    # A stale confirmation may be acknowledged or rejected, but never written again.
    try:
        await attempt()
    except (meeting_history.HistoryConflict, calendar.CalendarConflictError, AppointmentOwnershipError, BookingLimitReachedError):
        pass
    assert _put_count(case) == confirmed_puts
    assert case.calendar.writes == confirmed_writes
    assert case.calendar.events["confirmed"] == confirmed_event
    row = _only_card(case.db, event_id="confirmed", meeting_id=pending["meeting_id"])
    assert row["state"] == ("scheduled" if action == "booked" else "cancelled")
    assert _changes(case.db, action) == [applied]


async def _operation(case, kind):
    service = BookingService(db=case.db)
    target = case.calendar.add_slot("target", days=3)
    if kind == "reschedule":
        case.calendar.add_slot("source", days=2)
        assert await service.book_appointment(101, "Synthetic", None, case.calendar.slot("source"))
        operation = case.reschedule

        async def start():
            return await operation.start(101, deepcopy(case.calendar.events["source"]), case.calendar.slot("target"))
    else:
        seed_completed_meeting(case)
        operation = RecurringRuleReplacementService(case.db, service)
        start_time = dt.datetime.fromisoformat(target["start"]["dateTime"])

        async def start():
            return await operation.start(101, start_time.weekday(), "12:00", "Synthetic", None,
                                         case.calendar.slot("target"))

    _allow_legacy_import(case.db)
    return operation, start


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reschedule", "initial-recurring"])
async def test_refresh_during_interrupted_claim_does_not_import_second_meeting(booking_scenario, kind):
    case = booking_scenario
    operation, start = await _operation(case, kind)
    case.calendar.interrupt_after_write_id = "target"
    with pytest.raises(asyncio.CancelledError):
        await start()
    pending = operation.pending(101)
    assert pending["phase"] == "claim"
    initial_records = _records(case.db)
    original_id, = [r["meeting_id"] for r in initial_records if r["event_id"] != "past-session"]
    initial_writes = deepcopy(case.calendar.writes)
    initial_puts = _put_count(case)

    await _safe_refresh(case.db)
    assert operation.pending(101) == pending
    assert _records(case.db) == initial_records
    assert _put_count(case) == initial_puts
    assert case.calendar.writes == initial_writes

    assert (await operation.resume(101)).status == "success"
    assert operation.pending(101) is None
    row = _only_card(case.db, event_id="target", meeting_id=original_id,
                     recurring=kind == "initial-recurring")
    assert row["state"] == "scheduled"
    final_writes = deepcopy(case.calendar.writes)
    final_puts = _put_count(case)
    refreshed = await meeting_history.refresh(case.db, 101, dt.datetime.now(DEFAULT_TIMEZONE))
    assert refreshed.imported == 0
    _only_card(case.db, event_id="target", meeting_id=original_id, recurring=kind == "initial-recurring")
    assert _put_count(case) == final_puts
    assert case.calendar.writes == final_writes


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reschedule", "initial-recurring"])
@pytest.mark.parametrize("complete_during_read", [False, True], ids=["pending", "completed"])
async def test_journal_started_during_refresh_cannot_apply_stale_calendar_snapshot(
        booking_scenario, monkeypatch, kind, complete_during_read):
    case = booking_scenario
    operation, start = await _operation(case, kind)
    original_list = meeting_history.calendar.list_events
    after_operation = {}

    async def list_then_start(*args, **kwargs):
        snapshot = await original_list(*args, **kwargs)
        if complete_during_read:
            assert (await start()).status == "success"
            assert operation.pending(101) is None
        else:
            case.calendar.interrupt_after_write_id = "target"
            with pytest.raises(asyncio.CancelledError):
                await start()
            assert operation.pending(101)["phase"] == "claim"
        after_operation.update(records=_records(case.db), writes=deepcopy(case.calendar.writes),
                               puts=_put_count(case))
        return snapshot

    monkeypatch.setattr(meeting_history.calendar, "list_events", list_then_start)
    await _safe_refresh(case.db)
    assert after_operation  # The mutation ran while refresh was awaiting Calendar.
    assert _records(case.db) == after_operation["records"]
    assert _put_count(case) == after_operation["puts"]
    assert case.calendar.writes == after_operation["writes"]
    monkeypatch.setattr(meeting_history.calendar, "list_events", original_list)
    if not complete_during_read:
        assert (await operation.resume(101)).status == "success"
    assert operation.pending(101) is None
    row = _only_card(case.db, event_id="target", recurring=kind == "initial-recurring")
    assert row["state"] == "scheduled"
