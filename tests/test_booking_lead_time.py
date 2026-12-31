"""The configured 14-hour booking boundary is shared by picks, moves and waitlist."""

import datetime as dt
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from appointment_bot import config, google_calendar_services as calendar, rescheduling, waitlist
from appointment_bot.calendar_event_types import event_interval
from appointment_bot.handlers import booking_handlers, constants as c
from appointment_bot.handlers.states import State
from appointment_bot import services, google_calendar_client
from appointment_bot.database_models import NotificationOutbox, AppointmentActivity
from appointment_bot.notifications import NotificationService


BOUNDARIES = [(14 * 3600 - 1, False), (14 * 3600, True), (15 * 3600, True), (17 * 3600, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True], ids=["client-14h", "admin-future"])
@pytest.mark.parametrize("wait", ["limit", "oauth"])
async def test_service_revalidates_booking_time_after_waits(booking_scenario, monkeypatch, admin, wait):
    case = booking_scenario
    slot = case.calendar.slot(case.calendar.add_slot("late-confirmation"))
    start = dt.datetime.fromisoformat(slot["start_obj"]["dateTime"])
    lead = dt.timedelta(0) if admin else dt.timedelta(hours=14)
    before = start - lead - dt.timedelta(seconds=1)
    after = start - lead + dt.timedelta(seconds=1)
    monkeypatch.setattr(services, "datetime", frozen_module(before))
    booking = services.BookingService(NotificationService(case.db), db=case.db)

    async def advance(*args, **kwargs):
        monkeypatch.setattr(services, "datetime", frozen_module(after))
        return False if wait == "limit" else "synthetic-token"

    if wait == "limit":
        monkeypatch.setattr(booking, "check_booking_limit", advance)
    else:
        monkeypatch.setattr(google_calendar_client, "get_valid_token", advance)
        monkeypatch.setattr(booking, "check_booking_limit", AsyncMock(return_value=False))
    with pytest.raises(calendar.CalendarConflictError):
        await booking._book_appointment_unlocked(101, "Synthetic", None, slot,
                                               booked_by_admin=1001 if admin else None)
    assert not case.calendar.writes
    with case.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0
        assert session.query(AppointmentActivity).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds,allowed", BOUNDARIES)
async def test_service_enforces_fourteen_hour_boundary_with_real_gateway(booking_scenario, monkeypatch, seconds, allowed):
    case = booking_scenario
    slot = case.calendar.slot(case.calendar.add_slot("boundary"))
    start = dt.datetime.fromisoformat(slot["start_obj"]["dateTime"])
    monkeypatch.setattr(services, "datetime", frozen_module(start - dt.timedelta(seconds=seconds)))
    if allowed:
        assert await case.booking.book_appointment(101, "Synthetic", None, slot)
        assert len(case.calendar.writes) == 1
    else:
        with pytest.raises(calendar.CalendarConflictError):
            await case.booking.book_appointment(101, "Synthetic", None, slot)
        assert not case.calendar.writes


@pytest.mark.asyncio
async def test_client_lock_wait_does_not_extend_booking_confirmation(booking_scenario, monkeypatch):
    case = booking_scenario
    slot = case.calendar.slot(case.calendar.add_slot("waiting-client"))
    start = dt.datetime.fromisoformat(slot["start_obj"]["dateTime"])
    before = start - dt.timedelta(hours=14, seconds=1)
    monkeypatch.setattr(services, "datetime", frozen_module(before))
    lock = case.booking._get_user_operation_lock(101)
    await lock.acquire()
    task = asyncio.create_task(case.booking.book_appointment(101, "Synthetic", None, slot))
    try:
        await asyncio.sleep(0)
        assert not task.done() and not case.calendar.writes
        monkeypatch.setattr(services, "datetime", frozen_module(before + dt.timedelta(seconds=2)))
    finally:
        lock.release()
    with pytest.raises(calendar.CalendarConflictError):
        await asyncio.wait_for(task, 2)
    assert not case.calendar.writes


@pytest.mark.parametrize("value", ["2030-01-01T22:30:00+00:00", "2030-01-02T01:30:00+03:00", "2030-01-02T01:30:00"])
def test_booking_admin_notice_uses_moscow_date_and_time(value):
    notice = services.BookingService._booking_notification_text(101, "Synthetic", None, {"start_obj": {"dateTime": value}})
    assert "02-01-2030" in notice and "01:30" in notice


def frozen_module(now):
    """Replace one module's clock without modifying Python's shared datetime class."""
    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    return SimpleNamespace(datetime=FrozenDateTime, date=dt.date, time=dt.time,
                           timedelta=dt.timedelta, timezone=dt.timezone)


def event(event_id, start, *, utc=False):
    zone = dt.timezone.utc if utc else config.DEFAULT_TIMEZONE
    return {
        "id": event_id, "etag": '"synthetic-version"', "summary": config.settings.FREE_SLOT_SUMMARY,
        "start": {"dateTime": start.astimezone(zone).isoformat()},
        "end": {"dateTime": (start + dt.timedelta(hours=1)).astimezone(zone).isoformat()},
    }


def test_all_booking_consumers_use_the_actual_fourteen_hour_configuration():
    # Do not patch this value: the test must fail against the former 18-hour config.
    assert config.BOOKING_LEAD_TIME_HOURS == 14
    assert calendar.BOOKING_LEAD_TIME_HOURS == config.BOOKING_LEAD_TIME_HOURS
    assert rescheduling.BOOKING_LEAD_TIME_HOURS == config.BOOKING_LEAD_TIME_HOURS
    assert waitlist.BOOKING_LEAD_TIME_HOURS == config.BOOKING_LEAD_TIME_HOURS


@pytest.mark.asyncio
@pytest.mark.parametrize("clock", ["2030-01-01T20:00:00+03:00", "2030-01-01T01:00:00+03:00"])
@pytest.mark.parametrize("utc", [False, True], ids=["moscow", "utc"])
@pytest.mark.parametrize("single_day", [False, True], ids=["range", "get_free_slots"])
async def test_slot_pickers_exclude_one_second_before_boundary_but_include_fourteen_fifteen_and_seventeen_hours(
    monkeypatch, clock, utc, single_day,
):
    now = dt.datetime.fromisoformat(clock)
    monkeypatch.setattr(calendar, "datetime", frozen_module(now))
    events = [event(str(seconds), now + dt.timedelta(seconds=seconds), utc=utc) for seconds, _ in BOUNDARIES]
    listing = AsyncMock(return_value=events)
    monkeypatch.setattr(calendar, "_list_events", listing)
    boundary_date = (now + dt.timedelta(hours=14)).date()

    if single_day:
        slots = await calendar.get_free_slots(boundary_date.isoformat())
    else:
        by_date = await calendar.get_free_slots_for_date_range(now.date(), now.date() + dt.timedelta(days=1))
        assert set(by_date) == {boundary_date.isoformat()}
        slots = by_date[boundary_date.isoformat()]

    assert [slot["event_id"] for slot in slots] == [str(seconds) for seconds, allowed in BOUNDARIES if allowed]
    assert [slot["time_str"] for slot in slots] == [
        (now + dt.timedelta(seconds=seconds)).strftime("%H:%M") for seconds, allowed in BOUNDARIES if allowed
    ]
    listing.assert_awaited_once()
    params = listing.await_args.args[0]
    assert dt.datetime.fromisoformat(params["timeMin"]).utcoffset() == dt.timedelta(hours=3)
    assert dt.datetime.fromisoformat(params["timeMax"]).utcoffset() == dt.timedelta(hours=3)


@pytest.mark.parametrize("seconds,allowed", BOUNDARIES)
@pytest.mark.parametrize("utc", [False, True], ids=["moscow", "utc"])
def test_rescheduling_obeys_the_same_boundary_across_midnight(monkeypatch, seconds, allowed, utc):
    now = dt.datetime.fromisoformat("2030-01-01T20:00:00+03:00")
    monkeypatch.setattr(rescheduling, "dt", frozen_module(now))
    source = event("source", now + dt.timedelta(days=2), utc=utc)
    target = event("target", now + dt.timedelta(seconds=seconds), utc=utc)
    slot = {"event_id": target["id"], "etag": target["etag"],
            "start_obj": target["start"], "end_obj": target["end"]}
    assert rescheduling.suitable_slot(source, slot) is allowed


@pytest.mark.parametrize("seconds,allowed", BOUNDARIES)
@pytest.mark.parametrize("utc", [False, True], ids=["moscow", "utc"])
def test_waitlist_eligibility_obeys_the_same_boundary_across_midnight(seconds, allowed, utc):
    now = dt.datetime.fromisoformat("2030-01-01T20:00:00+03:00")
    database = Mock()
    service = waitlist.WaitlistService(database, Mock(), Mock(), clock=lambda: now.timestamp())
    target = event("target", now + dt.timedelta(seconds=seconds), utc=utc)
    # This is the same timezone normalization used by offer validation/scanning.
    interval = event_interval(target["start"], target["end"])
    subscription = {"weekdays_mask": sum(1 << day for day in range(7)), "start_minute": 0, "end_minute": 1440}
    assert service._fits(subscription, interval) is allowed
    database.get_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, 0, 30, 31, 32])
async def test_typed_date_and_calendar_picker_use_the_same_inclusive_horizon(monkeypatch, offset):
    now = dt.datetime.fromisoformat("2030-01-01T00:00:00+03:00")
    for module in (calendar, booking_handlers):
        monkeypatch.setattr(module, "datetime", frozen_module(now))
    events = [event(str(day), now + dt.timedelta(days=day, hours=16)) for day in range(33)]
    listing = AsyncMock(return_value=events)
    monkeypatch.setattr(calendar, "_list_events", listing)
    context = SimpleNamespace(user_data={})
    dates = await booking_handlers._load_booking_dates(context)
    assert len(dates) == config.MAX_MANUAL_BOOKING_DAYS_AHEAD
    assert dates[-1] == (now.date() + dt.timedelta(days=config.MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)).isoformat()
    listing.reset_mock()
    chosen = now.date() + dt.timedelta(days=offset)
    update = SimpleNamespace(message=SimpleNamespace(text=chosen.strftime("%d.%m.%Y"), reply_text=AsyncMock()),
                             effective_chat=SimpleNamespace(id=101, type="private"))
    state = await booking_handlers.handle_manual_date_input(update, context)
    assert (state is State.TIME) == (chosen.isoformat() in dates)
    assert listing.await_count == int(chosen.isoformat() in dates)
    if state is State.TIME:
        assert context.user_data[c.UD_SELECTED_DATE] == chosen.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize("offset,allowed", [(-1, False), (30, True), (31, False), (32, False)])
async def test_confirmation_cannot_reuse_a_selection_outside_the_horizon(monkeypatch, offset, allowed):
    from test_booking_confirmation import _scenario

    now = dt.datetime.fromisoformat("2030-01-01T12:00:00+03:00")
    monkeypatch.setattr(booking_handlers, "datetime", frozen_module(now))
    update, context, service, selected = _scenario()
    start = now + dt.timedelta(days=offset, hours=3)
    selected.update(start_obj={"dateTime": start.isoformat()},
                    end_obj={"dateTime": (start + dt.timedelta(hours=1)).isoformat()}, time_str="15:00")
    context.user_data[c.UD_SELECTED_DATE] = start.date().isoformat()
    update.callback_query.data = "select_time:15:00"
    await booking_handlers.handle_time_callback(update, context)
    token = context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]
    update.callback_query.data = f"booking_confirm:{token}"
    available = AsyncMock(return_value=[selected])
    monkeypatch.setattr(calendar, "get_free_slots", available)

    await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    assert service.book_appointment.await_count == int(allowed)
    assert available.await_count == int(allowed)
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data
