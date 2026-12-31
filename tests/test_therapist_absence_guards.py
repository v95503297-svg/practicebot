"""All booking paths respect absences, while secured transfers recover safely."""

import asyncio
import datetime as dt
from copy import deepcopy

import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import google_calendar_services as calendar
from appointment_bot.admin_booking import AdminBookingService
from appointment_bot.config import settings
from appointment_bot.database_models import Client, NotificationOutbox, RecurringBooking
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.rescheduling import RescheduleService, owned
from appointment_bot.therapist_absences import TherapistAbsenceService, TherapistUnavailableError
from appointment_bot.waitlist import WaitlistService

from test_rescheduling import FakeCalendar, slot


def event_day(event):
    return dt.datetime.fromisoformat(event["start"]["dateTime"]).date().isoformat()


async def exclude(scenario, event):
    service = TherapistAbsenceService(scenario.db)
    day = event_day(event)
    await service.save(settings.ADMIN_IDS[0], service.preview(settings.ADMIN_IDS[0], day, day))
    return service


@pytest.mark.asyncio
async def test_stale_ordinary_choice_is_rejected_and_picker_hides_vacation(booking_scenario):
    s = booking_scenario
    event = s.calendar.add_slot("vacation")
    selected = s.calendar.slot(event)
    service = await exclude(s, event)
    with pytest.raises(TherapistUnavailableError):
        await s.booking.book_appointment(101, "Synthetic", None, selected)
    assert s.calendar.writes == []
    assert await calendar.get_free_slots(event_day(event), absence_service=service) == []
    # Existing callers without injection remain compatible; final writes never
    # rely on this optional presentation filter alone.
    assert len(await calendar.get_free_slots(event_day(event))) == 1


@pytest.mark.asyncio
async def test_admin_options_hide_dates_and_stale_confirmation_is_rejected(booking_scenario):
    s = booking_scenario
    event = s.calendar.add_slot("vacation")
    service = AdminBookingService(s.db, s.booking)
    admin = settings.ADMIN_IDS[0]
    before = await service.options(admin, 101)
    assert event_day(event) in before["slots_by_date"]
    await exclude(s, event)
    assert (await service.options(admin, 101))["slots_by_date"] == {}
    with pytest.raises(TherapistUnavailableError):
        await service.book(admin, 101, before["client"], s.calendar.slot(event))
    assert s.calendar.writes == []


@pytest.mark.asyncio
async def test_regular_replacement_does_not_cancel_old_meetings_for_unavailable_choice(booking_scenario):
    seed_completed_meeting(booking_scenario)
    s = booking_scenario
    old = s.calendar.add_slot("old")
    destination = s.calendar.add_slot("vacation", days=3)
    with s.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(101, 1, "12:00")
        rule_id = rule.id
    await s.booking.book_appointment(101, "Synthetic", None, s.calendar.slot(old), recurring_subscription_id=rule_id)
    before = deepcopy(s.calendar.events["old"])
    s.calendar.writes.clear()
    await exclude(s, destination)
    with pytest.raises(TherapistUnavailableError):
        await s.recurring.replace_subscription_and_book(
            101, dt.date.fromisoformat(event_day(destination)).weekday(), "12:00",
            "Synthetic", None, s.calendar.slot(destination),
        )
    assert s.calendar.writes == []
    assert s.calendar.events["old"] == before
    with s.db.get_session() as session:
        assert session.get(RecurringBooking, rule_id).day_of_week == 1


@pytest.mark.asyncio
async def test_regular_renewal_skips_therapist_holiday_without_changing_rule(booking_scenario):
    s = booking_scenario
    event = s.calendar.add_slot("vacation")
    weekday = dt.date.fromisoformat(event_day(event)).weekday()
    with s.db.get_session() as session:
        rule_id = RecurringBookingRepository(session).create_or_update(101, weekday, "12:00").id
    await exclude(s, event)
    await s.recurring.process_recurring_bookings(s.context)
    assert s.calendar.writes == []
    s.bot.send_message.assert_not_awaited()
    with s.db.get_session() as session:
        assert session.get(RecurringBooking, rule_id).day_of_week == weekday


@pytest.mark.asyncio
async def test_waitlist_hides_absence_and_suppresses_already_queued_offer(booking_scenario):
    s = booking_scenario
    event = s.calendar.add_slot("vacation")
    notifications = NotificationService(s.db)
    waiting = WaitlistService(s.db, s.booking, notifications)
    waiting.subscribe(101, [dt.date.fromisoformat(event_day(event)).weekday()], 12 * 60, 14 * 60)
    assert (await waiting.scan())["enqueued"] == 1
    with s.db.get_session() as session:
        row = session.query(NotificationOutbox).one()
        queued = {column.name: getattr(row, column.name) for column in NotificationOutbox.__table__.columns}
    await exclude(s, event)
    assert not await waiting.validate_offer(queued)
    assert (await waiting.scan())["enqueued"] == 0
    assert s.calendar.writes == []


@pytest.mark.asyncio
async def test_absence_save_waits_for_inflight_booking_without_cancelling_it(booking_scenario):
    s = booking_scenario
    event = s.calendar.add_slot("inflight")
    reached, release = asyncio.Event(), asyncio.Event()
    async def pause_put(*args):
        reached.set()
        await release.wait()
    s.calendar.before_write = pause_put
    booking = asyncio.create_task(s.booking.book_appointment(101, "Synthetic", None, s.calendar.slot(event)))
    await reached.wait()
    absence = TherapistAbsenceService(s.db)
    day = event_day(event)
    saving = asyncio.create_task(absence.save(settings.ADMIN_IDS[0], absence.preview(settings.ADMIN_IDS[0], day, day)))
    await asyncio.sleep(0)
    assert not saving.done()
    release.set()
    assert await booking
    await saving
    assert owned(s.calendar.events["inflight"], 101)
    assert len(s.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("write_point,status,writes", [("before", "unchanged", []), ("after", "success", ["new", "old"])])
async def test_new_absence_blocks_unsecured_recovery_but_preserves_secured_transfer(
    booking_scenario, monkeypatch, write_point, status, writes,
):
    s = booking_scenario
    with s.db.get_session() as session:
        session.add(Client(chat_id=123, name="Synthetic transfer"))
        session.commit()
    fake = FakeCalendar()
    monkeypatch.setattr(calendar, "get_event", fake.get)
    monkeypatch.setattr(calendar, "update_event", fake.put)
    monkeypatch.setattr(calendar, "get_raw_user_appointments", fake.appointments)
    service = RescheduleService(s.db)
    fake.failure = ("new", write_point)
    assert (await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))).status == "pending"
    await exclude(s, fake.events["new"])
    assert (await RescheduleService(s.db).resume(123)).status == status
    assert [event_id for event_id, _ in fake.writes] == writes
    assert owned(fake.events["old" if write_point == "before" else "new"], 123)
    assert service.pending(123) is None


@pytest.mark.asyncio
async def test_transfer_preflight_does_not_create_journal_for_absence(booking_scenario, monkeypatch):
    s = booking_scenario
    with s.db.get_session() as session:
        session.add(Client(chat_id=123, name="Synthetic transfer"))
        session.commit()
    fake = FakeCalendar()
    monkeypatch.setattr(calendar, "get_event", fake.get)
    monkeypatch.setattr(calendar, "update_event", fake.put)
    monkeypatch.setattr(calendar, "get_raw_user_appointments", fake.appointments)
    await exclude(s, fake.events["new"])
    service = RescheduleService(s.db)
    with pytest.raises(TherapistUnavailableError):
        await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    assert service.pending(123) is None
    assert fake.writes == []
