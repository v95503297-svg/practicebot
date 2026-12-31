"""Recurring lifecycles through real services, SQLite and Calendar HTTP transport."""

import datetime as dt
import hashlib
from itertools import count
from types import SimpleNamespace

import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import google_calendar_services as calendar
from appointment_bot import scheduler_recurring
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import RecurringBookingSkip
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.rescheduling import RescheduleService
from appointment_bot.scheduler_recurring import RecurringBookingScheduler
from appointment_bot.services import BookingService


async def _free_slot(event):
    date = dt.datetime.fromisoformat(event["start"]["dateTime"]).date().isoformat()
    slots = await calendar.get_free_slots(date)
    return next(slot for slot in slots if slot["event_id"] == event["id"])


def _assert_rule_and_skip(db, rule_id, weekday, skipped_date):
    with db.get_session() as session:
        rule = RecurringBookingRepository(session).get_by_chat_id(101)
        assert (rule.id, rule.day_of_week, rule.time) == (rule_id, weekday, "12:00")
        skips = session.query(RecurringBookingSkip).all()
        assert [(skip.subscription_id, skip.target_date) for skip in skips] == [
            (rule_id, skipped_date),
        ]


def _assert_new_booking_notices(bot, baseline):
    notices = bot.send_message.await_args_list[baseline:]
    assert [notice.args[0] for notice in notices] == [settings.NOTIFY_USER_ID, 101]
    assert notices[1].args[1].startswith("✅ Созданы регулярные записи:\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("source_id", ["first", "second"], ids=["initial-booking", "automatic-booking"])
async def test_recurring_move_restart_extend_and_cancel_preserves_original_skip(
    booking_scenario, source_id, monkeypatch,
):
    seed_completed_meeting(booking_scenario)
    # Advance only the scheduler's notification pacing clock; its real delays
    # are covered by separate unit tests. The event loop clock stays untouched.
    notification_clock = count(start=0, step=2)
    monkeypatch.setattr(
        scheduler_recurring, "time", SimpleNamespace(monotonic=notification_clock.__next__),
    )
    scenario = booking_scenario
    transport = scenario.calendar
    first = transport.add_slot("first", days=2)
    second = transport.add_slot("second", days=9)
    destination = transport.add_slot("moved", days=3 if source_id == "first" else 10)
    weekday = dt.datetime.fromisoformat(first["start"]["dateTime"]).weekday()

    # Establish the rule using the same service that creates its first booking.
    created = await scenario.recurring.replace_subscription_and_book(
        chat_id=101,
        day_of_week=weekday,
        time="12:00",
        user_name="Тестовый клиент",
        telegram_contact=None,
        slot_info=await _free_slot(first),
        expected_rule=(),
    )
    assert created.schedule_changed is False
    notification_count = scenario.bot.send_message.await_count
    await scenario.recurring.process_recurring_bookings(scenario.context)
    _assert_new_booking_notices(scenario.bot, notification_count)
    assert {event["id"] for event in await calendar.get_raw_user_appointments(101)} == {
        "first", "second",
    }
    assert transport.events["first"]["extendedProperties"]["private"]["booking_origin"] == "manual"
    assert transport.events["second"]["extendedProperties"]["private"] == {
        "telegram_chat_id": "101",
        "booking_origin": "recurring",
        "recurring_subscription_id": str(created.subscription_id),
        "bot_free_color_id": "default",
        "meeting_history_operation": hashlib.sha256(f"booked:101:second:{second['etag']}".encode()).hexdigest(),
    }
    assert transport.events["first"]["colorId"] == transport.events["second"]["colorId"] == "4"

    source = await calendar.get_event(source_id)
    skipped_date = dt.datetime.fromisoformat(source["start"]["dateTime"]).date().isoformat()
    result = await scenario.reschedule.start(101, source, await _free_slot(destination))
    assert result.status == "success"
    assert transport.events[source_id]["summary"] == settings.FREE_SLOT_SUMMARY
    assert "telegram_chat_id" not in transport.events[source_id]["extendedProperties"]["private"]
    moved_private = transport.events["moved"]["extendedProperties"]["private"]
    assert moved_private["booking_origin"] == "manual"
    assert "recurring_subscription_id" not in moved_private
    _assert_rule_and_skip(scenario.db, created.subscription_id, weekday, skipped_date)
    assert scenario.reschedule.pending(101) is None

    # Fresh connections and services must honour the persisted skip, even when
    # the old slot is still available and another week has just been published.
    db_url = str(scenario.db.engine.url)
    scenario.db.engine.dispose()
    reopened = Database(db_url)
    try:
        recurring = RecurringBookingScheduler(reopened, BookingService())
        assert RescheduleService(reopened).pending(101) is None
        transport.add_slot("third", days=16)
        notification_count = scenario.bot.send_message.await_count
        await recurring.process_recurring_bookings(scenario.context)
        _assert_new_booking_notices(scenario.bot, notification_count)
        retained_id = "second" if source_id == "first" else "first"
        assert {event["id"] for event in await calendar.get_raw_user_appointments(101)} == {
            retained_id, "moved", "third",
        }
        assert transport.events["third"]["extendedProperties"]["private"]["recurring_subscription_id"] == str(
            created.subscription_id,
        )
        notification_count = scenario.bot.send_message.await_count
        await recurring.process_recurring_bookings(scenario.context)
        assert scenario.bot.send_message.await_count == notification_count
        assert [event_id for event_id, _ in transport.writes] == [
            "first", "second", "moved", source_id, "third",
        ]

        # Cancelling the moved manual appointment must not erase the original
        # exception or change the regular weekday when the horizon fills again.
        moved = await calendar.get_event("moved")
        assert await recurring.cancel_appointment("moved", 101, expected_etag=moved["etag"])
        transport.add_slot("fourth", days=23)
        notification_count = scenario.bot.send_message.await_count
        await recurring.process_recurring_bookings(scenario.context)
        _assert_new_booking_notices(scenario.bot, notification_count)
        assert {event["id"] for event in await calendar.get_raw_user_appointments(101)} == {
            retained_id, "third", "fourth",
        }
        _assert_rule_and_skip(reopened, created.subscription_id, weekday, skipped_date)
        assert {slot["event_id"] for slot in await calendar.get_free_slots(skipped_date)} == {source_id}
        assert transport.events["moved"]["summary"] == settings.FREE_SLOT_SUMMARY
        assert "telegram_chat_id" not in transport.events["moved"].get("extendedProperties", {}).get("private", {})
        notification_count = scenario.bot.send_message.await_count
        await recurring.process_recurring_bookings(scenario.context)
        assert scenario.bot.send_message.await_count == notification_count
        assert [event_id for event_id, _ in transport.writes] == [
            "first", "second", "moved", source_id, "third", "moved", "fourth",
        ]
    finally:
        reopened.engine.dispose()
