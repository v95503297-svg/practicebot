"""Past recurring dates must not become missing-slot alerts after a session."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import scheduler_recurring as recurring
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database import Database
from appointment_bot.database_models import Base, Client, RecurringBooking


@pytest.fixture
def recurring_clock(monkeypatch):
    target = DEFAULT_TIMEZONE.localize(dt.datetime(2030, 1, 3, 10))
    clock = SimpleNamespace(now=target, target=target)

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz) if tz is not None else clock.now.replace(tzinfo=None)

    monkeypatch.setattr(recurring, "datetime", SimpleNamespace(
        datetime=FrozenDateTime, date=dt.date, time=dt.time, timedelta=dt.timedelta,
    ))
    db = Database("sqlite:///:memory:")
    Base.metadata.create_all(db.engine)
    booking = SimpleNamespace(check_booking_limit=AsyncMock(return_value=False),
                              book_appointment=AsyncMock(return_value=True),
                              notify_admin_of_new_booking=AsyncMock())
    scanner = recurring.RecurringBookingScheduler(db, booking)
    scanner._notify_recurring_problem = AsyncMock()
    scanner._send_notification = AsyncMock()
    monkeypatch.setattr(recurring.gc_services, "get_user_appointments_batch", AsyncMock(return_value={101: []}))
    slots = AsyncMock(return_value={})
    fresh = AsyncMock(return_value=[])
    monkeypatch.setattr(recurring.gc_services, "get_free_slots_for_date_range", slots)
    monkeypatch.setattr(recurring.gc_services, "get_free_slots", fresh)
    monkeypatch.setattr(recurring, "MAX_MANUAL_BOOKING_DAYS_AHEAD", 1)

    def save_rule(cadence="weekly"):
        day = target.date()
        values = dict(day_of_week=day.weekday(), time="10:00")
        if cadence == "fortnightly":
            values.update(interval_weeks=2, anchor_date=day.isoformat())
        elif cadence == "second-weekday":
            first = day - dt.timedelta(days=2)
            values.update(day_of_week=first.weekday(), time="12:00", anchor_date=first.isoformat(),
                          second_day_of_week=day.weekday(), second_time="10:00")
        with db.get_session() as session:
            session.add(Client(chat_id=101, name="Synthetic client"))
            session.add(RecurringBooking(id=1, chat_id=101, **values))
            session.commit()

    clock.save_rule, clock.scanner, clock.booking = save_rule, scanner, booking
    clock.slots, clock.fresh = slots, fresh
    yield clock
    db.engine.dispose()


def slot(start, event_id="future"):
    return {"event_id": event_id, "etag": '"synthetic-version"', "time_str": start.strftime("%H:%M"),
            "start_obj": {"dateTime": start.isoformat()},
            "end_obj": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()}}


@pytest.mark.asyncio
@pytest.mark.parametrize("cadence", ["weekly", "fortnightly", "second-weekday"])
@pytest.mark.parametrize("seconds_after_start", [0, 1, 5 * 3600])
async def test_started_occurrence_does_not_report_missing_slot_or_attempt_booking(recurring_clock, cadence, seconds_after_start):
    case = recurring_clock
    case.save_rule(cadence)
    case.now = case.target + dt.timedelta(seconds=seconds_after_start)

    await case.scanner.process_recurring_bookings(SimpleNamespace(bot=AsyncMock()))

    case.scanner._notify_recurring_problem.assert_not_awaited()
    case.booking.book_appointment.assert_not_awaited()
    case.fresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_future_missing_occurrence_under_fourteen_hours_still_warns(recurring_clock):
    case = recurring_clock
    case.save_rule()
    case.now = case.target - dt.timedelta(seconds=1)

    await case.scanner.process_recurring_bookings(SimpleNamespace(bot=AsyncMock()))

    case.scanner._notify_recurring_problem.assert_awaited_once()
    assert case.scanner._notify_recurring_problem.await_args.args[2] == case.target.date()
    case.booking.book_appointment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("still_listed", [False, True])
async def test_occurrence_starting_during_calendar_refresh_is_not_warned_or_booked(recurring_clock, monkeypatch, still_listed):
    case = recurring_clock
    case.save_rule()
    case.now = case.target - dt.timedelta(hours=16)
    monkeypatch.setattr(recurring, "MAX_MANUAL_BOOKING_DAYS_AHEAD", 2)
    target_slot = slot(case.target)
    case.slots.return_value = {case.target.date().isoformat(): [target_slot]}

    async def refreshed(_date, *, include_recommendations):
        assert include_recommendations is False
        case.now = case.target
        return [target_slot] if still_listed else []

    case.fresh.side_effect = refreshed
    await case.scanner.process_recurring_bookings(SimpleNamespace(bot=AsyncMock()))

    case.fresh.assert_awaited_once()
    case.scanner._notify_recurring_problem.assert_not_awaited()
    case.booking.book_appointment.assert_not_awaited()


@pytest.mark.asyncio
async def test_past_occurrence_does_not_prevent_booking_the_following_week(recurring_clock, monkeypatch):
    case = recurring_clock
    case.save_rule()
    case.now = case.target + dt.timedelta(hours=1)
    monkeypatch.setattr(recurring, "MAX_MANUAL_BOOKING_DAYS_AHEAD", 8)
    next_slot = slot(case.target + dt.timedelta(days=7))
    case.slots.return_value = {(case.target.date() + dt.timedelta(days=7)).isoformat(): [next_slot]}
    case.fresh.return_value = [next_slot]

    await case.scanner.process_recurring_bookings(SimpleNamespace(bot=AsyncMock()))

    case.scanner._notify_recurring_problem.assert_not_awaited()
    case.booking.book_appointment.assert_awaited_once()
    assert case.booking.book_appointment.await_args.kwargs["slot_info"] == next_slot
