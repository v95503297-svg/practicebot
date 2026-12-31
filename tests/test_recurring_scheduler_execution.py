"""Execution, fairness and notification pacing of recurring scans."""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter

from appointment_bot import scheduler_recurring as recurring
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database import (
    Client,
    ClientRepository,
    Database,
    RecurringBookingRepository,
    RecurringBookingSkipRepository,
)
from appointment_bot.services import BookingService, CancellationResult


@pytest.fixture
def notification_clock(mocker):
    """Advance only the scheduler's clock; never delay the test suite."""
    clock = SimpleNamespace(now=100.0, waits=[])
    real_sleep = asyncio.sleep

    async def sleep(delay):
        clock.waits.append(delay)
        clock.now += delay
        await real_sleep(0)

    mocker.patch.object(recurring, "time", SimpleNamespace(monotonic=lambda: clock.now))
    mocker.patch.object(recurring.asyncio, "sleep", side_effect=sleep)
    return clock


@pytest.fixture
def execution(mocker, notification_clock):
    db = Database("sqlite:///:memory:")
    db.init_models()
    tomorrow = datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=1)
    # One candidate date per rule keeps these execution tests focused.
    mocker.patch.object(recurring, "MAX_MANUAL_BOOKING_DAYS_AHEAD", 2)
    booking = BookingService()
    mocker.patch.object(booking, "book_appointment", new=AsyncMock(return_value=True))
    mocker.patch.object(booking, "check_booking_limit", new=AsyncMock(return_value=False))
    mocker.patch.object(booking, "cancel_appointment_with_details", new=AsyncMock())
    appointments = mocker.patch.object(
        recurring.gc_services, "get_user_appointments_batch",
        new=AsyncMock(return_value={}),
    )
    slots = []
    available = mocker.patch.object(
        recurring.gc_services, "get_free_slots_for_date_range",
        new=AsyncMock(return_value={tomorrow.isoformat(): slots}),
    )
    fresh = mocker.patch.object(
        recurring.gc_services, "get_free_slots", new=AsyncMock(return_value=slots),
    )

    def add_rule(chat_id, time="10:00"):
        with db.get_session() as session:
            ClientRepository(session).save(Client(chat_id=chat_id, name=f"Клиент {chat_id}"))
            rule = RecurringBookingRepository(session).create_or_update(
                chat_id=chat_id, day_of_week=tomorrow.weekday(), time=time,
            )
            rule_id = rule.id
        slots.append({
            "event_id": f"slot-{chat_id}",
            "etag": '"version-1"',
            "time_str": time,
            "start_obj": {"dateTime": f"{tomorrow.isoformat()}T{time}:00+03:00"},
            "end_obj": {"dateTime": (datetime.datetime.fromisoformat(
                f"{tomorrow.isoformat()}T{time}:00+03:00",
            ) + datetime.timedelta(hours=1)).isoformat()},
        })
        return rule_id

    bot = SimpleNamespace(send_message=AsyncMock())
    yield SimpleNamespace(
        db=db, tomorrow=tomorrow, booking=booking, appointments=appointments,
        available=available, fresh=fresh, add_rule=add_rule, slots=slots,
        scheduler=recurring.RecurringBookingScheduler(db, booking),
        bot=bot, context=SimpleNamespace(bot=bot),
    )
    db.engine.dispose()


@pytest.mark.asyncio
async def test_full_horizons_do_not_add_per_client_delay(execution, notification_clock):
    for chat_id in range(100, 200):
        execution.add_rule(chat_id)
    execution.booking.check_booking_limit.return_value = True

    await execution.scheduler.process_recurring_bookings(execution.context)

    assert execution.booking.check_booking_limit.await_count == 100
    assert not any(delay > 0 for delay in notification_clock.waits)
    execution.bot.send_message.assert_not_awaited()
    execution.booking.book_appointment.assert_not_awaited()
    execution.fresh.assert_not_awaited()
    execution.appointments.assert_awaited_once()
    execution.available.assert_awaited_once()


@pytest.mark.asyncio
async def test_booking_paces_actual_admin_and_client_notifications(
        execution, notification_clock,
):
    execution.add_rule(123)

    await execution.scheduler.process_recurring_bookings(execution.context)

    execution.booking.book_appointment.assert_awaited_once()
    messages = execution.bot.send_message.await_args_list
    assert [call.args[0] for call in messages] == [1001, 123]
    assert "Новая запись" in messages[0].args[1]
    assert "Созданы регулярные записи" in messages[1].args[1]
    assert [delay for delay in notification_clock.waits if delay > 0] == [1.0]


@pytest.mark.asyncio
async def test_background_refresh_uses_fresh_etag_without_recommendations(execution):
    execution.add_rule(123)
    fresh_slot = {**execution.slots[0], "etag": '"fresh-version"'}
    execution.fresh.return_value = [fresh_slot]

    await execution.scheduler.process_recurring_bookings(execution.context)

    execution.fresh.assert_awaited_once_with(
        execution.tomorrow.isoformat(), include_recommendations=False,
    )
    execution.booking.book_appointment.assert_awaited_once()
    assert execution.booking.book_appointment.await_args.kwargs["slot_info"] == fresh_slot
    assert execution.slots[0]["etag"] == '"version-1"'


@pytest.mark.asyncio
async def test_idle_time_counts_toward_notification_interval(notification_clock):
    scheduler = recurring.RecurringBookingScheduler(None, BookingService())
    bot = SimpleNamespace(send_message=AsyncMock())

    await scheduler._send_notification(bot, 123, "first")
    notification_clock.now += 0.4
    await scheduler._send_notification(bot, 123, "second")
    notification_clock.now += 2
    await scheduler._send_notification(bot, 123, "third")

    assert notification_clock.waits == pytest.approx([0.6])
    assert bot.send_message.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", [4, datetime.timedelta(seconds=4)])
async def test_server_cooldown_is_preserved_without_repeating_failed_send(
        notification_clock, retry_after,
):
    scheduler = recurring.RecurringBookingScheduler(None, BookingService())
    error = RetryAfter(retry_after)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[error, None]))

    with pytest.raises(RetryAfter):
        await scheduler._send_notification(bot, 123, "first")
    bot.send_message.assert_awaited_once_with(123, "first")
    assert notification_clock.waits == []

    await scheduler._send_notification(bot, 456, "second")

    assert notification_clock.waits == pytest.approx([4.1])
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_concurrent_notifications_are_spaced(notification_clock):
    scheduler = recurring.RecurringBookingScheduler(None, BookingService())
    sent_at = []

    async def send_message(chat_id, text):
        sent_at.append(notification_clock.now)

    bot = SimpleNamespace(send_message=send_message)
    await asyncio.gather(*(
        scheduler._send_notification(bot, chat_id, "message")
        for chat_id in range(3)
    ))

    assert sent_at == [100.0, 101.0, 102.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete_rule", "cancel_occurrence"])
async def test_user_mutation_runs_between_clients_and_prevents_rebooking(execution, operation):
    execution.add_rule(101, "10:00")
    second_id = execution.add_rule(202, "11:00")
    entered = asyncio.Event()
    release = asyncio.Event()
    mutation_started = asyncio.Event()

    async def fresh_slots(_date, *, include_recommendations):
        assert include_recommendations is False
        entered.set()
        await release.wait()
        return execution.slots

    execution.fresh.side_effect = fresh_slots

    async def mutate():
        mutation_started.set()
        if operation == "delete_rule":
            return await execution.scheduler.delete_subscription(202)
        execution.booking.cancel_appointment_with_details.return_value = CancellationResult(
            cancelled=True,
            target_date=execution.tomorrow.isoformat(),
            target_time="11:00",
            recurring_subscription_id=second_id,
        )
        return await execution.scheduler.cancel_appointment("second-event", 202)

    scan = asyncio.create_task(execution.scheduler.process_recurring_bookings(execution.context))
    mutation = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        mutation = asyncio.create_task(mutate())
        await asyncio.wait_for(mutation_started.wait(), timeout=2)
        assert not mutation.done()  # Cannot interrupt a client's in-flight operation.
        release.set()
        await asyncio.wait_for(asyncio.gather(scan, mutation), timeout=2)
        assert mutation.result()
    finally:
        release.set()
        tasks = [task for task in (scan, mutation) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    execution.booking.book_appointment.assert_awaited_once()
    assert execution.booking.book_appointment.await_args.kwargs["chat_id"] == 101
    execution.fresh.assert_awaited_once()
    with execution.db.get_session() as session:
        if operation == "delete_rule":
            assert RecurringBookingRepository(session).get_by_chat_id(202) is None
        else:
            assert RecurringBookingSkipRepository(session).get_dates(
                second_id, execution.tomorrow.isoformat(), execution.tomorrow.isoformat(),
            ) == {execution.tomorrow.isoformat()}


@pytest.mark.asyncio
async def test_calendar_snapshot_does_not_block_rule_deletion(execution):
    execution.add_rule(101)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def load_appointments(*args, **kwargs):
        entered.set()
        await release.wait()
        return {}

    execution.appointments.side_effect = load_appointments
    scan = asyncio.create_task(execution.scheduler.process_recurring_bookings(execution.context))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        result = await asyncio.wait_for(execution.scheduler.delete_subscription(101), timeout=2)
        assert result.rule_deleted
        release.set()
        await asyncio.wait_for(scan, timeout=2)
    finally:
        release.set()
        if not scan.done():
            scan.cancel()
        await asyncio.gather(scan, return_exceptions=True)

    execution.booking.book_appointment.assert_not_awaited()
    execution.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["calendar", "client"])
async def test_overlapping_scan_is_skipped_and_cancellation_releases_locks(execution, phase):
    execution.add_rule(101)
    entered = asyncio.Event()
    release = asyncio.Event()
    blocked_call = execution.appointments if phase == "calendar" else execution.fresh

    async def block(*args, **kwargs):
        entered.set()
        await release.wait()
        return blocked_call.return_value

    blocked_call.side_effect = block
    scan = asyncio.create_task(execution.scheduler.process_recurring_bookings(execution.context))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        await asyncio.wait_for(
            execution.scheduler.process_recurring_bookings(execution.context), timeout=2,
        )
        execution.appointments.assert_awaited_once()
    finally:
        scan.cancel()
        with pytest.raises(asyncio.CancelledError):
            await scan

    blocked_call.side_effect = None
    await asyncio.wait_for(
        execution.scheduler.process_recurring_bookings(execution.context), timeout=2,
    )
    assert execution.appointments.await_count == 2
    execution.booking.book_appointment.assert_awaited_once()


@pytest.mark.asyncio
async def test_failure_for_one_client_does_not_stop_the_next(execution):
    execution.add_rule(101, "10:00")
    execution.add_rule(202, "11:00")
    execution.fresh.side_effect = [RuntimeError("calendar unavailable"), execution.slots]

    await execution.scheduler.process_recurring_bookings(execution.context)

    execution.booking.book_appointment.assert_awaited_once()
    assert execution.booking.book_appointment.await_args.kwargs["chat_id"] == 202
