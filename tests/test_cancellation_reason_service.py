"""Optional reasons stay in confirmed cancellation notices, not Calendar metadata."""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import seed_completed_meeting
from telegram.error import TimedOut

from appointment_bot import google_calendar_services as calendar
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import NotificationOutbox, PendingRecurringOperation, RecurringBookingSkip
from appointment_bot.notifications import NotificationService
from appointment_bot.recurring_cancellation import RecurringCancellationService
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import (
    AppointmentOwnershipError,
    BookingService,
    MAX_CANCELLATION_REASON_LENGTH,
    normalize_cancellation_reason,
)


def _notice(db, key):
    with db.get_session() as session:
        row = session.get(NotificationOutbox, key)
        assert row is not None
        return SimpleNamespace(
            text=row.text, status=row.status, recipient_id=row.recipient_id,
            due_at=row.due_at, attempts=row.attempts,
        )


@pytest.mark.parametrize("reason, expected", [
    (None, None), (" \n\t ", None),
    ("заболел", "заболел"), ("отпуск", "отпуск"),
    ("решил закончить сотрудничество с терапевтом", "решил закончить сотрудничество с терапевтом"),
    ("  Свой\n\tвариант  ", "Свой вариант"),
    ("🙂" * MAX_CANCELLATION_REASON_LENGTH, "🙂" * MAX_CANCELLATION_REASON_LENGTH),
])
def test_reason_normalization(reason, expected):
    assert normalize_cancellation_reason(reason) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["cancel_appointment", "cancel_appointment_with_details", "cancel_appointments"])
@pytest.mark.parametrize("reason", ["я" * 501, 123, "bad\0text", "bad\ud800text"])
async def test_invalid_reason_is_rejected_before_calendar_access(mocker, entry_point, reason):
    read = mocker.patch.object(calendar, "get_event", new=AsyncMock())
    write = mocker.patch.object(calendar, "update_event", new=AsyncMock())
    service = BookingService()
    event = ["one", "two"] if entry_point == "cancel_appointments" else "one"

    with pytest.raises(ValueError):
        await getattr(service, entry_point)(event, 101, cancellation_reason=reason)

    read.assert_not_awaited()
    write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "заболел", "отпуск", "решил закончить сотрудничество с терапевтом"])
async def test_reason_is_in_same_confirmed_admin_notice_only(booking_scenario, reason, caplog):
    s = booking_scenario
    event = s.calendar.add_slot("reason-event")
    await s.booking.book_appointment(101, "Synthetic Client", None, s.calendar.slot(event))
    selected = await calendar.get_event(event["id"])
    service = BookingService(NotificationService(s.db))

    result = await service.cancel_appointment_with_details(
        event["id"], 101, expected_etag=selected["etag"], cancellation_reason=reason,
    )

    notice = _notice(s.db, result.notification_key)
    assert notice.recipient_id == settings.NOTIFY_USER_ID
    assert "Synthetic Client" in notice.text
    assert "отменил запись на" in notice.text
    if reason:
        assert notice.text.endswith(f"Причина отмены (со слов клиента): {reason}")
        assert reason not in _notice(s.db, result.client_notification_key).text
        assert reason not in str(s.calendar.writes)
        assert reason not in caplog.text
    else:
        assert notice.text.endswith("Причина не указана.")
    with s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 2
    assert len(s.calendar.writes) == 2
    assert s.calendar.events[event["id"]]["summary"] == settings.FREE_SLOT_SUMMARY


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    None, "заболел", "отпуск", "решил закончить сотрудничество с терапевтом",
    "  [Свой вариант](https://example.invalid)\n<b>без разметки</b>  ",
])
async def test_reason_survives_retry_restart_and_cannot_be_overwritten(booking_scenario, reason):
    s = booking_scenario
    event = s.calendar.add_slot("retry-reason")
    await s.booking.book_appointment(101, "Synthetic Client", None, s.calendar.slot(event))
    now = [2_000_000_000]
    service = BookingService(NotificationService(s.db, clock=lambda: now[0]))
    expected = normalize_cancellation_reason(reason) or "Причина не указана."
    result = await service.cancel_appointment_with_details(event["id"], 101, cancellation_reason=reason)
    key = result.notification_key
    original_text = _notice(s.db, key).text
    s.bot.send_message.side_effect = TimedOut("Synthetic transport failure")
    await service.notify_admin_of_cancellation(s.bot, 101, "", "", notification_key=key)
    assert _notice(s.db, key).status == "pending"

    s.db.engine.dispose()
    reopened = Database(str(s.db.engine.url))
    try:
        now[0] += 30
        restarted = BookingService(NotificationService(reopened, clock=lambda: now[0]))
        s.bot.send_message.reset_mock()
        s.bot.send_message.side_effect = None
        for _ in range(2):
            await restarted.notify_admin_of_cancellation(
                s.bot, 101, "Unverified name", "Unverified time",
                notification_key=key, cancellation_reason="Different reason",
            )
        assert _notice(reopened, key).status == "sent"
        assert _notice(reopened, key).text == original_text
        assert original_text.endswith(expected)
        s.bot.send_message.assert_awaited_once_with(chat_id=settings.NOTIFY_USER_ID, text=original_text)
        assert len(s.calendar.writes) == 2
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["intent", "released"])
@pytest.mark.parametrize("reason", [
    None, "заболел", "отпуск", "решил закончить сотрудничество с терапевтом",
    "  [Свой вариант](https://example.invalid)\n<b>без разметки</b>  ",
])
async def test_recurring_reason_survives_interrupted_cancellation_and_recovery(
        booking_scenario, monkeypatch, phase, reason):
    s = booking_scenario
    event = s.calendar.add_slot("interrupted-reason")
    start = datetime.datetime.fromisoformat(event["start"]["dateTime"])
    with s.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(
            chat_id=101, day_of_week=start.weekday(), time=start.strftime("%H:%M"),
        )
        rule_id = rule.id
    await s.booking.book_appointment(101, "Synthetic Client", None, s.calendar.slot(event), rule_id)
    source = await calendar.get_event(event["id"])
    s.calendar.writes.clear()
    service = BookingService(NotificationService(s.db))
    resume = RecurringCancellationService.resume
    if phase == "intent":
        async def interrupted(*args):
            raise asyncio.CancelledError()
        monkeypatch.setattr(RecurringCancellationService, "resume", interrupted)
    else:
        s.calendar.interrupt_after_write_id = event["id"]
    with pytest.raises(asyncio.CancelledError):
        await service.cancel_appointment_with_details(
            event["id"], 101, expected_etag=source["etag"], cancellation_reason=reason,
        )
    monkeypatch.setattr(RecurringCancellationService, "resume", resume)
    pending = RecurringCancellationService(s.db, service).pending(101)
    assert pending["reason"] == normalize_cancellation_reason(reason)
    with s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0
        assert session.get(RecurringBookingSkip, (rule_id, start.date().isoformat())) is not None

    s.db.engine.dispose()
    reopened = Database(str(s.db.engine.url))
    try:
        restarted = BookingService(NotificationService(reopened))
        recovery = RecurringCancellationService(reopened, restarted)
        result = await recovery.resume(101)
        assert result
        assert await recovery.resume(101) is None
        assert len(s.calendar.writes) == 1
        with reopened.get_session() as session:
            assert session.get(PendingRecurringOperation, 101) is None
            assert RecurringBookingRepository(session).get_by_chat_id(101).id == rule_id
            assert session.get(RecurringBookingSkip, (rule_id, start.date().isoformat())) is not None
        notice = _notice(reopened, result.notification_key)
        assert notice.text.endswith(normalize_cancellation_reason(reason) or "Причина не указана.")
        for _ in range(2):
            await restarted.notify_admin_of_cancellation(
                s.bot, 101, "New draft", "New time", notification_key=result.notification_key,
                cancellation_reason="Different reason",
            )
        s.bot.send_message.assert_awaited_once_with(chat_id=settings.NOTIFY_USER_ID, text=notice.text)
        assert _notice(reopened, result.notification_key).status == "sent"
        assert len(s.calendar.writes) == 1
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_bulk_reason_applies_only_to_successfully_cancelled_events(booking_scenario):
    seed_completed_meeting(booking_scenario)
    s = booking_scenario
    for event_id, owner, day in [("one", 101, 2), ("two", 101, 3), ("other", 202, 4)]:
        event = s.calendar.add_slot(event_id, days=day)
        await s.booking.book_appointment(owner, "Synthetic Client", None, s.calendar.slot(event))
    service = BookingService(NotificationService(s.db))

    result = await service.cancel_appointments(
        ["one", "two", "missing", "other"], 101, cancellation_reason="отпуск",
    )

    assert (result.cancelled, result.already_absent, result.failed) == (2, 1, 1)
    assert len(result.notification_keys) == 2
    for key in result.notification_keys:
        assert _notice(s.db, key).text.endswith("Причина отмены (со слов клиента): отпуск")
    with s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 4
    assert s.calendar.events["other"]["extendedProperties"]["private"]["telegram_chat_id"] == "202"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["owner", "etag", "write"])
async def test_rejected_cancellation_never_enqueues_reason(booking_scenario, mocker, failure):
    s = booking_scenario
    event = s.calendar.add_slot("failed-reason")
    await s.booking.book_appointment(101, "Synthetic Client", None, s.calendar.slot(event))
    selected = await calendar.get_event(event["id"])
    if failure == "write":
        mocker.patch.object(calendar, "update_event", new=AsyncMock(side_effect=calendar.CalendarServiceError("failure")))
    service = BookingService(NotificationService(s.db))
    with pytest.raises((AppointmentOwnershipError, calendar.CalendarServiceError)):
        await service.cancel_appointment_with_details(
            event["id"], 202 if failure == "owner" else 101,
            expected_etag="outdated" if failure == "etag" else selected["etag"],
            cancellation_reason="Private reason",
        )
    with s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0


@pytest.mark.asyncio
async def test_scheduler_preserves_single_recurring_skip_and_forwards_reason(booking_scenario):
    s = booking_scenario
    event = s.calendar.add_slot("recurring-reason")
    start = datetime.datetime.fromisoformat(event["start"]["dateTime"])
    with s.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(
            chat_id=101, day_of_week=start.weekday(), time=start.strftime("%H:%M"),
        )
        rule_id = rule.id
    await s.booking.book_appointment(101, "Synthetic Client", None, s.calendar.slot(event), rule_id)
    selected = await calendar.get_event(event["id"])
    service = BookingService(NotificationService(s.db))
    scheduler = SchedulerService(s.db, service)

    assert await scheduler.cancel_appointment(
        event["id"], 101, expected_etag=selected["etag"], cancellation_reason="заболел",
    )

    key = service.cancellation_notification_key(event["id"], selected["etag"])
    assert _notice(s.db, key).text.endswith("Причина отмены (со слов клиента): заболел")
    with s.db.get_session() as session:
        assert RecurringBookingRepository(session).get_by_chat_id(101).id == rule_id
        skips = session.query(RecurringBookingSkip).all()
        assert [(skip.subscription_id, skip.target_date) for skip in skips] == [(rule_id, start.date().isoformat())]


@pytest.mark.asyncio
async def test_legacy_direct_notification_includes_plain_reason():
    bot = SimpleNamespace(send_message=AsyncMock())
    reason = "<b>Отпуск</b> [и другое](https://example.invalid)"
    await BookingService().notify_admin_of_cancellation(
        bot, 101, "Synthetic Client", "12-10-2030 в 12:00", cancellation_reason=reason,
    )
    args = bot.send_message.await_args
    assert args.args[0] == settings.NOTIFY_USER_ID
    assert args.args[1].endswith(reason)
    assert not args.kwargs.get("parse_mode")


@pytest.mark.asyncio
async def test_legacy_failure_does_not_log_reason(caplog):
    reason = "SENSITIVE_CLIENT_REASON"
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimedOut(reason)))
    await BookingService().notify_admin_of_cancellation(
        bot, 101, "Synthetic Client", "12-10-2030 в 12:00", cancellation_reason=reason,
    )
    assert "cancellation_notification_delivery_failed error_type=TimedOut" in caplog.text
    assert reason not in caplog.text


def test_cancellation_notice_stays_within_telegram_limit_even_with_emoji():
    reason = "🙂" * MAX_CANCELLATION_REASON_LENGTH
    text = BookingService._cancellation_notification_text(101, "🙂" * 5000, "🙂" * 5000, reason)
    assert len(text.encode("utf-16-le")) // 2 < 4096
    assert text.endswith(reason)
