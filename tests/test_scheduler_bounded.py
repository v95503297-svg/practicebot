"""Bounded recovery and independent jobs retain lifecycle protection."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import Mock, AsyncMock
import pytest
from appointment_bot.scheduler import SchedulerService
from appointment_bot.client_admin import ClientDeletionBusyError


@pytest.mark.asyncio
async def test_thousand_pending_intents_advance_past_poison_record_without_starvation():
    service = SchedulerService(Mock(), Mock())
    service.booking_service._get_user_operation_lock.side_effect = lambda _: asyncio.Lock()
    pending = list(range(1, 1002))
    seen = []
    queries = []
    def page(*, after_id=None, limit=None):
        queries.append((after_id, limit))
        return [v for v in pending if after_id is None or v > after_id][:limit]
    async def resume(chat_id):
        seen.append(chat_id)
        if chat_id == 1:
            raise ValueError('Synthetic corrupt intent')
    service.rescheduling.pending_ids = page
    service.rescheduling.resume = resume
    for _ in range(101):
        before = len(seen)
        await service.recover_reschedules(NS(bot=Mock()))
        assert len(seen) - before <= 10
    assert seen == pending
    pending.insert(0, 0)
    await service.recover_reschedules(NS(bot=Mock()))
    assert seen[-10:] == pending[:10]
    assert all(limit == 10 for _, limit in queries)


@pytest.mark.asyncio
async def test_elapsed_budget_is_checked_between_attempts_without_cancelling_writes(monkeypatch):
    service = SchedulerService(Mock(), Mock())
    service.booking_service._get_user_operation_lock.side_effect = lambda _: asyncio.Lock()
    service.rescheduling.pending_ids = lambda **_: [1, 2]
    clock = [0]
    monkeypatch.setattr('appointment_bot.scheduler.time.monotonic', lambda: clock[0])
    finished = []
    async def resume(cid):
        clock[0] = 20
        await asyncio.sleep(0)
        finished.append(cid)
    service.rescheduling.resume = resume
    await service.recover_reschedules(NS(bot=Mock()))
    assert finished == [1]
    assert service._reschedule_recovery_cursor == 1
    assert not service._client_data_lock.locked()


@pytest.mark.asyncio
async def test_slow_send_does_not_delay_other_stage_but_still_blocks_profile_deletion():
    reached, release = asyncio.Event(), asyncio.Event()
    async def send(_):
        reached.set()
        await release.wait()
    service = SchedulerService(Mock(), Mock(), notifications=NS(deliver=send, is_running=False),
                               goal_reminders=NS(scan=AsyncMock()))
    task = asyncio.create_task(service.deliver_notifications(NS(bot=Mock())))
    try:
        await asyncio.wait_for(reached.wait(), 3)
        await asyncio.wait_for(service.scan_goal_reminders(NS()), 3)
        service.goal_reminders.scan.assert_awaited_once()
        with pytest.raises(ClientDeletionBusyError):
            await service.delete_client_profiles([], Mock())
    finally:
        release.set()
        await task
    assert service._active_client_operations == 0


@pytest.mark.asyncio
async def test_deletion_guard_already_held_delays_new_background_stage():
    service = SchedulerService(Mock(), Mock(), goal_reminders=NS(scan=AsyncMock()))
    async with service._client_data_lock:
        task = asyncio.create_task(service.scan_goal_reminders(NS()))
        await asyncio.sleep(0)
        service.goal_reminders.scan.assert_not_awaited()
    await asyncio.wait_for(task, 3)
    service.goal_reminders.scan.assert_awaited_once()
