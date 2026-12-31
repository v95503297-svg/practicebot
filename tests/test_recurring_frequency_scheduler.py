"""Frequency rollout and replacement safety with offline Calendar and real SQLite."""

import datetime as dt
from itertools import count
from types import SimpleNamespace
import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import google_calendar_services as calendar
from appointment_bot import scheduler_recurring
from appointment_bot.database_models import RecurringBookingSkip
from appointment_bot.recurrence import rule_snapshot
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService
from appointment_bot.scheduler_recurring import RecurringRuleChangedError


@pytest.fixture(autouse=True)
def notification_clock(monkeypatch):
    clock = count(start=0, step=2)
    monkeypatch.setattr(scheduler_recurring, "time", SimpleNamespace(monotonic=clock.__next__))


def save_rule(scenario, *, interval_weeks=1, twice=False, first_days=2):
    first = scenario.calendar.today + dt.timedelta(days=first_days)
    second = first + dt.timedelta(days=2)
    with scenario.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(
            101, first.weekday(), "12:00", interval_weeks=interval_weeks,
            anchor_date=first.isoformat() if interval_weeks == 2 or twice else None,
            second_day_of_week=second.weekday() if twice else None,
            second_time="16:00" if twice else None,
        )
        return rule_snapshot(rule)


async def owned_ids():
    return [event["id"] for event in await calendar.get_raw_user_appointments(101)]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval, expected", [
    (1, ["week-0", "week-1", "week-2", "week-3"]),
    (2, ["week-0", "week-2"]),
])
async def test_rollout_obeys_weekly_or_anchored_fortnightly_parity(
    booking_scenario, interval, expected,
):
    scenario = booking_scenario
    save_rule(scenario, interval_weeks=interval)
    for index in range(4):
        scenario.calendar.add_slot(f"week-{index}", days=2 + index * 7)

    await scenario.recurring.process_recurring_bookings(scenario.context)
    assert await owned_ids() == expected
    writes = list(scenario.calendar.writes)
    await scenario.recurring.process_recurring_bookings(scenario.context)
    assert scenario.calendar.writes == writes
    for index in {0, 1, 2, 3} - {int(name[-1]) for name in expected}:
        assert scenario.calendar.events[f"week-{index}"]["summary"] == scenario.calendar.free_summary


@pytest.mark.asyncio
async def test_twice_weekly_fills_chronologically_under_shared_manual_booking_limit(booking_scenario):
    scenario = booking_scenario
    save_rule(scenario, twice=True)
    # Remain beyond the real 14h client boundary even when the suite runs late.
    manual = scenario.calendar.add_slot("manual", days=1, hour=16)
    await scenario.booking.book_appointment(101, "Synthetic", None, scenario.calendar.slot(manual))
    for week in range(3):
        scenario.calendar.add_slot(f"first-{week}", days=2 + week * 7)
        scenario.calendar.add_slot(f"second-{week}", days=4 + week * 7, hour=16)

    await scenario.recurring.process_recurring_bookings(scenario.context)

    assert await owned_ids() == ["manual", "first-0", "second-0", "first-1"]
    client_messages = [call.args[1] for call in scenario.bot.send_message.await_args_list if call.args[0] == 101]
    booked = next(message for message in client_messages if "Созданы регулярные записи" in message)
    assert f"{(scenario.calendar.today + dt.timedelta(days=4)).strftime('%d.%m.%Y')} в 16:00" in booked
    assert "second-1" not in await owned_ids()


@pytest.mark.asyncio
async def test_cancelled_second_weekday_is_not_recreated(booking_scenario):
    scenario = booking_scenario
    rule_id = save_rule(scenario, twice=True)[0]
    for week in range(3):
        scenario.calendar.add_slot(f"first-{week}", days=2 + week * 7)
        scenario.calendar.add_slot(f"second-{week}", days=4 + week * 7, hour=16)
    await scenario.recurring.process_recurring_bookings(scenario.context)
    assert "second-0" in await owned_ids()

    assert await scenario.recurring.cancel_appointment("second-0", 101)
    await scenario.recurring.process_recurring_bookings(scenario.context)

    assert await owned_ids() == ["first-0", "first-1", "second-1", "first-2"]
    with scenario.db.get_session() as session:
        assert [(skip.subscription_id, skip.target_date) for skip in session.query(RecurringBookingSkip)] == [
            (rule_id, (scenario.calendar.today + dt.timedelta(days=4)).isoformat()),
        ]


@pytest.mark.asyncio
async def test_fortnightly_cancellation_in_off_week_does_not_suppress_rule(booking_scenario):
    scenario = booking_scenario
    save_rule(scenario, interval_weeks=2)
    manual = scenario.calendar.add_slot("off-week-manual", days=9)
    await scenario.booking.book_appointment(101, "Synthetic", None, scenario.calendar.slot(manual))
    assert await scenario.recurring.cancel_appointment("off-week-manual", 101)
    with scenario.db.get_session() as session:
        assert session.query(RecurringBookingSkip).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["frequency", "anchor", "second_time"])
async def test_full_rule_snapshot_stops_stale_scheduler_and_confirmation(booking_scenario, change):
    scenario = booking_scenario
    original = save_rule(scenario, interval_weeks=2 if change == "anchor" else 1, twice=change == "second_time")
    candidate = scenario.recurring._load_recurring_candidates()[0]
    first = scenario.calendar.today + dt.timedelta(days=2)
    kwargs = {
        "interval_weeks": 2 if change in ("frequency", "anchor") else 1,
        "anchor_date": (first + dt.timedelta(days=14 if change == "anchor" else 0)).isoformat(),
        "second_day_of_week": (first + dt.timedelta(days=2)).weekday() if change == "second_time" else None,
        "second_time": "17:00" if change == "second_time" else None,
    }
    with scenario.db.get_session() as session:
        RecurringBookingRepository(session).create_or_update(101, first.weekday(), "12:00", **kwargs)
    assert not scenario.recurring._subscription_is_current(candidate)
    with pytest.raises(RecurringRuleChangedError):
        await scenario.recurring.replace_subscription_and_book(
            101, first.weekday(), "12:00", "Synthetic", None, {}, expected_rule=original,
        )
    assert not scenario.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["first_stale", "second_stale", "second_occupied", "second_missing"])
async def test_twice_replacement_validates_both_slots_before_releasing_old(booking_scenario, invalid):
    seed_completed_meeting(booking_scenario)
    scenario = booking_scenario
    previous = save_rule(scenario)
    old_event = scenario.calendar.add_slot("old-rule", days=2)
    await scenario.booking.book_appointment(
        101, "Synthetic", None, scenario.calendar.slot(old_event), recurring_subscription_id=previous[0],
    )
    first = scenario.calendar.add_slot("new-first", days=3, hour=13)
    second = scenario.calendar.add_slot("new-second", days=5, hour=16)
    primary = scenario.calendar.slot(first)
    secondary = scenario.calendar.slot(second)
    if invalid.endswith("stale"):
        scenario.calendar.events["new-first" if invalid == "first_stale" else "new-second"]["etag"] = '"changed"'
    elif invalid == "second_occupied":
        await scenario.booking.book_appointment(202, "Other synthetic", None, secondary)
    else:
        secondary = None
    scenario.calendar.writes.clear()
    first_date = scenario.calendar.today + dt.timedelta(days=3)
    second_date = scenario.calendar.today + dt.timedelta(days=5)

    with pytest.raises(calendar.CalendarConflictError):
        await scenario.recurring.replace_subscription_and_book(
            101, first_date.weekday(), "13:00", "Synthetic", None, primary,
            expected_rule=previous, anchor_date=first_date.isoformat(),
            second_day_of_week=second_date.weekday(), second_time="16:00", second_slot_info=secondary,
        )

    assert not scenario.calendar.writes
    assert await owned_ids() == ["old-rule"]
    with scenario.db.get_session() as session:
        assert rule_snapshot(RecurringBookingRepository(session).get_by_chat_id(101)) == previous


@pytest.mark.asyncio
async def test_twice_replacement_books_primary_then_scheduler_materializes_secondary(booking_scenario):
    seed_completed_meeting(booking_scenario)
    scenario = booking_scenario
    first = scenario.calendar.add_slot("first", days=2)
    second = scenario.calendar.add_slot("second", days=4, hour=16)
    first_date = scenario.calendar.today + dt.timedelta(days=2)
    second_date = scenario.calendar.today + dt.timedelta(days=4)
    service = SchedulerService(scenario.db, scenario.booking)

    result = await service.replace_recurring_booking(
        101, first_date.weekday(), "12:00", "Synthetic", None, scenario.calendar.slot(first),
        expected_rule=(), anchor_date=first_date.isoformat(),
        second_day_of_week=second_date.weekday(), second_time="16:00", second_slot_info=scenario.calendar.slot(second),
    )
    assert await owned_ids() == ["first"]
    with scenario.db.get_session() as session:
        rule = RecurringBookingRepository(session).get_by_chat_id(101)
        assert rule.id == result.subscription_id
        assert (rule.second_day_of_week, rule.second_time) == (second_date.weekday(), "16:00")

    await service.process_recurring_bookings(scenario.context)
    assert await owned_ids() == ["first", "second"]
    assert scenario.calendar.events["second"]["extendedProperties"]["private"]["recurring_subscription_id"] == str(result.subscription_id)


@pytest.mark.asyncio
async def test_missing_second_slot_warning_uses_second_time(booking_scenario):
    scenario = booking_scenario
    previous = save_rule(scenario, twice=True)
    first = scenario.calendar.add_slot("first", days=2)
    await scenario.booking.book_appointment(
        101, "Synthetic", None, scenario.calendar.slot(first), recurring_subscription_id=previous[0],
    )
    scenario.bot.send_message.reset_mock()

    await scenario.recurring.process_recurring_bookings(scenario.context)
    warnings = [call.args[1] for call in scenario.bot.send_message.await_args_list]
    assert len(warnings) == 2
    assert all("в 16:00" in message for message in warnings)
