"""Retention work is hourly; delivery and transient cleanup retry stay frequent."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from appointment_bot.scheduler import SchedulerService


@pytest.fixture
def housekeeping(mocker):
    notifications = NS(deliver=AsyncMock(), cleanup=Mock())
    scheduler = SchedulerService(Mock(), Mock(), notifications=notifications)
    history = mocker.patch("appointment_bot.appointment_history.cleanup")
    clock = mocker.patch("appointment_bot.scheduler.time.monotonic", return_value=1000)
    return NS(scheduler=scheduler, notifications=notifications, history=history, clock=clock, context=NS(bot=object()))


@pytest.mark.asyncio
async def test_every_delivery_tick_runs_but_housekeeping_once_per_hour(housekeeping):
    h = housekeeping
    for tick in range(121):
        h.clock.return_value = 1000 + 30 * tick
        await h.scheduler.notification_housekeeping(h.context)
        await h.scheduler.deliver_notifications(h.context)
        assert h.notifications.cleanup.call_count == (2 if tick == 120 else 1)
        assert h.history.call_count == h.notifications.cleanup.call_count
    assert h.notifications.deliver.await_count == 121
    assert h.scheduler._active_client_operations == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["notifications", "history"])
async def test_cleanup_failure_is_private_does_not_mask_delivery_and_retries_next_tick(housekeeping, caplog, cleanup):
    h = housekeeping
    failing = h.notifications.cleanup if cleanup == "notifications" else h.history
    failing.side_effect = RuntimeError("PRIVATE CLIENT DATA AND PATH")
    await h.scheduler.notification_housekeeping(h.context)
    await h.scheduler.deliver_notifications(h.context)
    assert h.scheduler._last_housekeeping is None
    assert "RuntimeError" in caplog.text
    assert "PRIVATE" not in caplog.text
    failing.side_effect = None
    h.clock.return_value += 30
    await h.scheduler.notification_housekeeping(h.context)
    assert h.scheduler._last_housekeeping == h.clock.return_value
    await h.scheduler.deliver_notifications(h.context)
    h.notifications.deliver.assert_awaited_with(h.context.bot)
    assert h.notifications.deliver.await_count == 2
    assert failing.call_count == 2


@pytest.mark.asyncio
async def test_successful_housekeeping_interval_starts_after_cleanup_finishes(housekeeping):
    h = housekeeping
    h.history.side_effect = lambda db: setattr(h.clock, "return_value", 1100)
    await h.scheduler.notification_housekeeping(h.context)
    assert h.scheduler._last_housekeeping == 1100
    h.clock.return_value = 4600
    await h.scheduler.notification_housekeeping(h.context)
    h.history.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_cleanup_releases_locks_and_does_not_record_success(housekeeping):
    h = housekeeping
    h.notifications.cleanup.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await h.scheduler.notification_housekeeping(h.context)
    assert h.scheduler._last_housekeeping is None
    assert not h.scheduler._housekeeping_lock.locked()
    assert h.scheduler._active_client_operations == 0
    h.history.assert_not_called()


@pytest.mark.asyncio
async def test_overlapping_deliveries_do_not_duplicate_retention_work(housekeeping):
    h = housekeeping
    reached, release = asyncio.Event(), asyncio.Event()
    entered = 0

    async def deliver(bot):
        nonlocal entered
        entered += 1
        if entered == 2:
            reached.set()
        await release.wait()

    h.notifications.deliver.side_effect = deliver
    jobs = [asyncio.create_task(h.scheduler.deliver_notifications(h.context)) for _ in range(2)]
    try:
        await asyncio.wait_for(reached.wait(), 3)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*jobs), 3)
    assert h.notifications.cleanup.call_count == 0
    await h.scheduler.notification_housekeeping(h.context)
    await h.scheduler.notification_housekeeping(h.context)
    h.notifications.cleanup.assert_called_once()
    h.history.assert_called_once_with(h.scheduler.db)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", range(6))
@pytest.mark.parametrize("cancelled", [False, True])
async def test_notification_stages_isolate_failures_but_propagate_cancellation(mocker, caplog, failed, cancelled):
    stages = [AsyncMock() for _ in range(6)]
    scheduler = SchedulerService(Mock(), Mock(), notifications=NS(deliver=stages[0]),
        goal_reminders=NS(scan=stages[1]), practice_reminders=NS(scan=stages[2]))
    for name, stage in zip(("scan_next_booking_reminders", "_recover_meeting_history", "_run_housekeeping"), stages[3:]):
        mocker.patch.object(scheduler, name, stage)
    active = []

    async def check_guard(*args):
        active.append(scheduler._active_client_operations)

    for stage in stages:
        stage.side_effect = check_guard
    stages[failed].side_effect = (asyncio.CancelledError("PRIVATE") if cancelled else RuntimeError("PRIVATE"))
    async def tick(index):
        await scheduler._run_notification_job(str(index), stages[index])
    for i in range(6):
        if cancelled and i == failed:
            with pytest.raises(asyncio.CancelledError):
                await tick(i)
        else:
            await tick(i)
    assert all(stage.await_count == 1 for stage in stages)
    assert ('notification_stage_failed' in caplog.text) is not cancelled
    assert "PRIVATE" not in caplog.text
    assert all(count == 1 for count in active)
    assert scheduler._active_client_operations == 0
    # A subsequent tick is allowed; there was no immediate retry in this one.
    stages[failed].side_effect = check_guard
    before = [stage.await_count for stage in stages]
    for i in range(6):
        await tick(i)
    assert [stage.await_count for stage in stages] == [count + 1 for count in before]
    assert scheduler._active_client_operations == 0
