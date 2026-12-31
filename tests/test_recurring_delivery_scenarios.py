"""Partial recurring success persists notifications before any delivery/restart."""

import datetime as dt
from types import SimpleNamespace

import pytest
from telegram.error import TimedOut

from appointment_bot import google_calendar_services as calendar
from appointment_bot.booking_presentation import format_booking_date
from appointment_bot.database_models import NotificationOutbox
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from appointment_bot.therapist_profile import FIRST_SESSION_PREPARATION_TEXT


@pytest.mark.asyncio
async def test_partial_recurring_success_survives_restart_and_retries_each_recipient(booking_scenario, monkeypatch):
    case = booking_scenario
    first = case.calendar.add_slot("first", days=2)
    second = case.calendar.add_slot("second", days=9)
    first_day = dt.datetime.fromisoformat(first["start"]["dateTime"]).date()
    second_day = dt.datetime.fromisoformat(second["start"]["dateTime"]).date()
    first_label = format_booking_date(first_day.isoformat(), relative=False)
    second_label = format_booking_date(second_day.isoformat(), relative=False)
    with case.db.get_session() as session:
        RecurringBookingRepository(session).create_or_update(101, first_day.weekday(), "12:00")
    clock = SimpleNamespace(now=1_800_000_000)

    def restart():
        outbox = NotificationService(case.db, clock=lambda: clock.now)
        return SchedulerService(case.db, BookingService(outbox, db=case.db), notifications=outbox)

    scheduler = restart()
    original = calendar.get_free_slots

    async def fail_on_second(day, **kwargs):
        if day == second_day.isoformat():
            raise calendar.CalendarUnavailableError("synthetic temporary outage")
        return await original(day, **kwargs)

    monkeypatch.setattr(calendar, "get_free_slots", fail_on_second)
    await scheduler.process_recurring_bookings(case.context)
    assert [event_id for event_id, _ in case.calendar.writes] == ["first"]
    case.bot.send_message.assert_not_awaited()
    with case.db.get_session() as session:
        rows = session.query(NotificationOutbox).all()
        assert len(rows) == 3 and all(row.status == "pending" for row in rows)
        assert sum(row.kind == "first_session" and row.recipient_id == 101 for row in rows) == 1
        first_notice = next(row.text for row in rows if row.recipient_id == 101 and row.kind == "booking")
        assert first_label in first_notice

    scheduler = restart()
    monkeypatch.setattr(calendar, "get_free_slots", original)
    await scheduler.process_recurring_bookings(case.context)
    await scheduler.process_recurring_bookings(case.context)
    assert [event_id for event_id, _ in case.calendar.writes] == ["first", "second"]
    case.bot.send_message.assert_not_awaited()
    with case.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 5
        assert session.query(NotificationOutbox).filter_by(kind="first_session").count() == 1

    delivered, attempts = [], []

    async def send(**kwargs):
        # Delivery is not serialized with other clients' recurring mutations.
        assert not scheduler._recurring._processing_lock.locked()
        identity = (kwargs["chat_id"], kwargs["text"])
        attempts.append(identity)
        if kwargs["chat_id"] == 101 and first_label in kwargs["text"] and attempts.count(identity) == 1:
            raise TimedOut("synthetic Telegram timeout")
        delivered.append(identity)

    case.bot.send_message.side_effect = send
    await scheduler.deliver_notifications(case.context)
    scheduler = restart()
    clock.now += 31
    await scheduler.deliver_notifications(case.context)
    await scheduler.deliver_notifications(case.context)
    assert len(delivered) == len(set(delivered)) == 5
    assert len(attempts) == 6
    client_messages = [text for recipient, text in delivered if recipient == 101]
    assert len(client_messages) == 3
    assert client_messages.count(FIRST_SESSION_PREPARATION_TEXT) == 1
    assert any(first_label in text for text in client_messages)
    assert any(second_label in text for text in client_messages)
    with case.db.get_session() as session:
        assert all(row.status == "sent" for row in session.query(NotificationOutbox))
