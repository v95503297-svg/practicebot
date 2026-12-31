"""Explicit retries preserve ETags and the immutable metadata of the winning PUT."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from appointment_bot import google_calendar_services as calendar, meeting_history as history
from appointment_bot.database_models import MeetingHistoryChange, MeetingRecord
from appointment_bot.google_calendar_client import CalendarWriteUncertainError
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import AppointmentOwnershipError


async def failed_cancellation(case, monkeypatch):
    case.calendar.add_slot("retry", days=2)
    assert await case.booking.book_appointment(101, "Synthetic", None, case.calendar.slot("retry"))
    real_update = calendar.update_event
    saved = {}

    async def uncertain(event_id, body, etag, **kwargs):
        saved.update(event_id=event_id, body=deepcopy(body), etag=etag)
        raise CalendarWriteUncertainError("Synthetic delayed write")

    monkeypatch.setattr(calendar, "update_event", uncertain)
    with pytest.raises(CalendarWriteUncertainError):
        await case.booking.cancel_appointment("retry", 101, cancellation_reason="Original reason")
    monkeypatch.setattr(calendar, "update_event", real_update)
    await SchedulerService(case.db, case.booking)._recover_meeting_history()
    return real_update, saved


@pytest.mark.asyncio
@pytest.mark.parametrize("old_wins", [True, False])
async def test_late_put_and_retry_keep_winning_reason_actor_and_one_meeting(
        booking_scenario, monkeypatch, old_wins):
    case = booking_scenario
    real_update, saved = await failed_cancellation(case, monkeypatch)
    original_id = saved["body"]["extendedProperties"]["private"][history.MARKER]

    async def delayed_original(event_id, body):
        case.calendar.before_write = None
        # A delayed remote request arrives after the fresh retry GET but before
        # its conditional PUT. Exactly one request may own the old ETag.
        await real_update(saved["event_id"], saved["body"], saved["etag"])

    if old_wins:
        case.calendar.before_write = delayed_original
        with pytest.raises(calendar.CalendarConflictError):
            await case.booking._cancel_appointment_unlocked(
                "retry", 101, cancelled_by_admin=1001, cancellation_reason="New reason")
    else:
        assert await case.booking._cancel_appointment_unlocked(
            "retry", 101, cancelled_by_admin=1001, cancellation_reason="New reason")
        with pytest.raises(calendar.CalendarConflictError):
            await real_update(saved["event_id"], saved["body"], saved["etag"])
    await SchedulerService(case.db, case.booking)._recover_meeting_history()
    winning_id = case.calendar.events["retry"]["extendedProperties"]["private"][history.MARKER]
    assert (winning_id == original_id) is old_wins
    with case.db.get_session() as session:
        record, = session.query(MeetingRecord).filter_by(chat_id=101).all()
        cancellations = session.query(MeetingHistoryChange).filter_by(chat_id=101, action="cancelled").all()
        winner, = [change for change in cancellations if change.phase == "applied"]
        assert winner.operation_id == winning_id
        assert winner.reason == record.reason == ("Original reason" if old_wins else "New reason")
        assert winner.actor == record.actor == ("client" if old_wins else "therapist")
        assert winner.actor_id == (101 if old_wins else 1001)
        assert record.state == "cancelled"
        assert all(change.phase in ("applied", "aborted") for change in cancellations)
    assert len(case.calendar.writes) == 2  # Initial booking + one cancellation.


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["unavailable", "owner", "etag", "interval"])
async def test_retry_rechecks_live_source_and_never_writes_if_unverifiable(
        booking_scenario, monkeypatch, tamper):
    case = booking_scenario
    case.calendar.add_slot("retry", days=2)
    selection = case.calendar.slot("retry")
    with monkeypatch.context() as patch:
        patch.setattr(calendar, "update_event", AsyncMock(side_effect=calendar.CalendarServiceError("Synthetic")))
        with pytest.raises(calendar.CalendarServiceError):
            await case.booking.book_appointment(101, "Synthetic", None, selection)
    await SchedulerService(case.db, case.booking)._recover_meeting_history()
    value = deepcopy(case.calendar.events["retry"])
    if tamper == "owner":
        value["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif tamper == "etag":
        value["etag"] = '"changed"'
    elif tamper == "interval":
        value["end"] = deepcopy(value["start"])
    reader = (AsyncMock(side_effect=calendar.CalendarServiceError("Synthetic")) if tamper == "unavailable"
              else AsyncMock(return_value=value))
    monkeypatch.setattr(history.calendar, "get_event", reader)
    with pytest.raises((history.HistoryConflict, history.HistoryUnavailable)):
        await case.booking.book_appointment(101, "Synthetic", None, selection)
    assert not case.calendar.writes
    assert not any(method == "PUT" for method, _, _ in case.calendar.requests)


@pytest.mark.asyncio
async def test_immediate_retry_before_worker_reuses_logical_meeting(booking_scenario, monkeypatch):
    case = booking_scenario
    case.calendar.add_slot("retry", days=2)
    with monkeypatch.context() as patch:
        patch.setattr(calendar, "update_event", AsyncMock(side_effect=calendar.CalendarServiceError("Synthetic")))
        with pytest.raises(calendar.CalendarServiceError):
            await case.booking.book_appointment(101, "Synthetic", None, case.calendar.slot("retry"))
    assert await case.booking.book_appointment(101, "Synthetic", None, case.calendar.slot("retry"))
    with case.db.get_session() as session:
        assert session.query(MeetingRecord).filter_by(chat_id=101).count() == 1
        assert session.query(MeetingHistoryChange).filter_by(chat_id=101, phase="applied").count() == 1
        assert session.query(MeetingHistoryChange).filter_by(chat_id=101, phase="pending").count() == 0
    assert len(case.calendar.writes) == 1


@pytest.mark.asyncio
async def test_delayed_cancellation_before_retry_get_is_reconciled_without_another_put(
        booking_scenario, monkeypatch):
    case = booking_scenario
    real_update, saved = await failed_cancellation(case, monkeypatch)
    await real_update(saved["event_id"], saved["body"], saved["etag"])
    writes = len(case.calendar.writes)
    with pytest.raises(AppointmentOwnershipError):
        await case.booking._cancel_appointment_unlocked(
            "retry", 101, cancelled_by_admin=1001, cancellation_reason="New reason")
    with case.db.get_session() as session:
        record, = session.query(MeetingRecord).filter_by(chat_id=101).all()
        change, = session.query(MeetingHistoryChange).filter_by(chat_id=101, action="cancelled").all()
        assert change.phase == "applied"
        assert record.state == "cancelled"
        assert change.reason == record.reason == "Original reason"
        assert change.actor == record.actor == "client"
        assert change.actor_id == 101
    assert len(case.calendar.writes) == writes == 2
