"""Recover stopped workers in-process without replaying known Telegram results."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import delete
from telegram.error import NetworkError

from appointment_bot.broadcast_repository import BroadcastRepository
from appointment_bot.broadcast_service import BroadcastService, RECOVERY_BATCH_SIZE
from appointment_bot.database_models import Broadcast, BroadcastRecipient, Client
from appointment_bot.repositories import ClientRepository, DatabaseOperationError
from appointment_bot.scheduler import SchedulerService


@pytest.fixture
def recovery(booking_scenario):
    case = booking_scenario
    case.clock = [100.0]
    case.service = BroadcastService(case.db, delay_seconds=0, clock=lambda: case.clock[0])
    case.job = case.service.create(1001, "Synthetic broadcast")
    return case


@pytest.mark.asyncio
@pytest.mark.parametrize("after_commit", [False, True])
async def test_failed_ack_replays_receipt_not_telegram(recovery, monkeypatch, after_commit):
    case = recovery
    original = case.service._mark_recipient

    def fail_once(*args):
        monkeypatch.setattr(case.service, "_mark_recipient", original)
        if after_commit:
            original(*args)
        raise DatabaseOperationError("Synthetic ack failure")

    monkeypatch.setattr(case.service, "_mark_recipient", fail_once)
    assert not await case.service.run(case.job.id, case.bot)
    assert case.service._pending_receipt == (case.job.id,101,"sent",1,None)
    case.bot.send_message.assert_awaited_once()
    assert await case.service.recover_pending(case.bot) == 0
    case.clock[0] += 30
    assert await case.service.recover_pending(case.bot) == 1
    assert case.service._pending_receipt is None
    assert case.service.get_progress(case.job.id).sent_count == 2
    recipient_calls = [call.kwargs["chat_id"] for call in case.bot.send_message.await_args_list]
    assert recipient_calls == [101,202,1001]
    assert not await case.service.recover_pending(case.bot)


@pytest.mark.asyncio
async def test_transient_read_failure_continues_without_restart(recovery, monkeypatch):
    case = recovery
    original = case.service._pending_chat_ids

    def fail_once(*args):
        monkeypatch.setattr(case.service, "_pending_chat_ids", original)
        raise DatabaseOperationError("Synthetic read failure")

    monkeypatch.setattr(case.service, "_pending_chat_ids", fail_once)
    assert not await case.service.run(case.job.id, case.bot)
    case.bot.send_message.assert_not_awaited()
    case.clock[0] += 30
    assert await case.service.recover_pending(case.bot) == 1
    assert case.service.get_progress(case.job.id).status == "completed"


@pytest.mark.asyncio
async def test_report_failure_does_not_log_private_exception_body_or_replay_audience(recovery, caplog):
    case = recovery
    private = "synthetic-private-token-and-report-body"

    async def send(**kwargs):
        if kwargs["chat_id"] == 1001:
            raise NetworkError(private)

    case.bot.send_message.side_effect = send
    assert await case.service.run(case.job.id, case.bot)
    assert case.service.get_progress(case.job.id).status == "completed"
    assert not await case.service.recover_pending(case.bot)
    assert [call.kwargs["chat_id"] for call in case.bot.send_message.await_args_list] == [101, 202, 1001]
    assert private not in caplog.text


@pytest.mark.asyncio
async def test_persistent_failure_has_capped_exponential_backoff(recovery, monkeypatch):
    case = recovery
    attempts = []

    def fail(*args):
        attempts.append(case.clock[0])
        raise DatabaseOperationError("Synthetic persistent failure")

    monkeypatch.setattr(case.service, "_pending_chat_ids", fail)
    assert not await case.service.run(case.job.id, case.bot)
    for delay in (30,60,120,240,480,900,900):
        assert not await case.service.recover_pending(case.bot)
        count = len(attempts)
        case.clock[0] += delay - 1
        assert not await case.service.recover_pending(case.bot)
        assert len(attempts) == count
        case.clock[0] += 1
        assert not await case.service.recover_pending(case.bot)
        assert len(attempts) == count + 1
    case.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_after_failed_ack_never_sends_remaining_audience(recovery, monkeypatch):
    case = recovery
    original = case.service._mark_recipient

    def fail_once(*args):
        monkeypatch.setattr(case.service, "_mark_recipient", original)
        raise DatabaseOperationError("Synthetic ack failure")

    monkeypatch.setattr(case.service, "_mark_recipient", fail_once)
    await case.service.run(case.job.id, case.bot)
    case.service.cancel(case.job.id)
    case.clock[0] += 30
    await case.service.recover_pending(case.bot)
    assert case.service._pending_receipt is None
    assert case.service.get_progress(case.job.id).status == "cancelled"
    case.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", ["profile", "broadcast"])
async def test_pending_ack_cannot_recreate_deleted_data(recovery, monkeypatch, deleted):
    case = recovery
    original = case.service._mark_recipient

    def fail_once(*args):
        monkeypatch.setattr(case.service, "_mark_recipient", original)
        raise DatabaseOperationError("Synthetic ack failure")

    monkeypatch.setattr(case.service, "_mark_recipient", fail_once)
    await case.service.run(case.job.id, case.bot)
    with case.db.get_session() as session:
        if deleted == "profile":
            assert ClientRepository(session).delete_all_user_data(101)
        else:
            session.execute(delete(BroadcastRecipient).where(BroadcastRecipient.broadcast_id == case.job.id))
            session.execute(delete(Broadcast).where(Broadcast.id == case.job.id))
            session.commit()
    case.clock[0] += 30
    await case.service.recover_pending(case.bot)
    assert case.service._pending_receipt is None
    with case.db.get_session() as session:
        assert session.get(BroadcastRecipient, (case.job.id,101)) is None
        if deleted == "profile":
            assert session.get(Client,101) is None
    assert [call.kwargs["chat_id"] for call in case.bot.send_message.await_args_list].count(101) == 1


@pytest.mark.asyncio
async def test_new_broadcast_waits_for_the_single_cached_receipt(recovery, monkeypatch):
    case = recovery
    original = case.service._mark_recipient

    def fail_once(*args):
        monkeypatch.setattr(case.service, "_mark_recipient", original)
        raise DatabaseOperationError("Synthetic ack failure")

    monkeypatch.setattr(case.service, "_mark_recipient", fail_once)
    await case.service.run(case.job.id, case.bot)
    cached = case.service._pending_receipt
    later = case.service.create(1001, "Another synthetic message")
    assert not await case.service.run(later.id, case.bot)
    assert case.service._pending_receipt == cached
    assert case.service.get_progress(later.id).status == "pending"
    case.clock[0] += 30
    await case.service.recover_pending(case.bot)
    assert case.service.get_progress(later.id).status == "completed"


@pytest.mark.asyncio
async def test_live_and_queued_workers_are_not_scheduled_twice(recovery):
    case = recovery
    reached, release = asyncio.Event(), asyncio.Event()

    async def send(**kwargs):
        if not reached.is_set():
            reached.set()
            await release.wait()

    case.bot.send_message.side_effect = send
    later = case.service.create(1001, "Another synthetic message")
    active = asyncio.create_task(case.service.run(case.job.id, case.bot))
    queued = None
    try:
        await asyncio.wait_for(reached.wait(), 3)
        queued = asyncio.create_task(case.service.run(later.id, case.bot))
        await asyncio.sleep(0)
        assert case.service._scheduled == {case.job.id,later.id}
        assert not await case.service.run(later.id, case.bot)
        assert not await case.service.recover_pending(case.bot)
    finally:
        release.set()
        await asyncio.wait_for(active, 3)
        if queued is not None:
            await asyncio.wait_for(queued, 3)
    assert not case.service._scheduled
    assert case.service.get_progress(case.job.id).sent_count == 2
    assert case.service.get_progress(later.id).sent_count == 2
    assert case.bot.send_message.await_count == 6


@pytest.mark.asyncio
async def test_recovery_is_bounded_and_rotates_past_deferred_ids(recovery, monkeypatch):
    case = recovery
    ids = [case.job.id] + [case.service.create(1001,"Synthetic").id for _ in range(RECOVERY_BATCH_SIZE + 2)]
    case.service._defer(ids[0], RuntimeError("Synthetic"))
    assert await case.service.recover_pending(case.bot) == RECOVERY_BATCH_SIZE - 1
    assert case.service.get_progress(ids[-1]).status == "pending"
    assert await case.service.recover_pending(case.bot) == len(ids) - RECOVERY_BATCH_SIZE
    case.clock[0] += 30
    assert await case.service.recover_pending(case.bot) == 1


@pytest.mark.asyncio
async def test_sqlite_scan_failure_is_safe_and_retryable(recovery, monkeypatch):
    case = recovery
    original = BroadcastRepository.get_resumable_ids

    def fail_once(*args, **kwargs):
        monkeypatch.setattr(BroadcastRepository,"get_resumable_ids",original)
        raise DatabaseOperationError("Synthetic scan failure")

    monkeypatch.setattr(BroadcastRepository,"get_resumable_ids",fail_once)
    assert not await case.service.recover_pending(case.bot)
    assert await case.service.recover_pending(case.bot) == 1


@pytest.mark.asyncio
async def test_dispatcher_returns_without_waiting_for_long_worker_and_never_duplicates(recovery):
    case = recovery
    reached, release = asyncio.Event(), asyncio.Event()

    async def send(**kwargs):
        reached.set()
        await release.wait()

    case.bot.send_message.side_effect = send
    application = SimpleNamespace(bot=case.bot, create_task=lambda coroutine, **kw: asyncio.create_task(coroutine))
    assert case.service.start_recovery(application)
    task = case.service._recovery_task
    assert case.service.is_running  # Includes queued, not-yet-started tasks.
    assert not case.service.start_recovery(application)
    try:
        await asyncio.wait_for(reached.wait(),3)
        case.clock[0] += 7200  # A long wait does not spawn a second sender.
        assert not case.service.start_recovery(application)
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(task,3)
    assert not case.service.is_running
    assert case.service.get_progress(case.job.id).sent_count == 2


@pytest.mark.asyncio
async def test_recovery_cancelled_before_start_can_be_dispatched_again(recovery):
    case = recovery
    application = SimpleNamespace(bot=case.bot, create_task=lambda coroutine, **kw: asyncio.create_task(coroutine))
    assert case.service.start_recovery(application)
    task = case.service._recovery_task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not case.service.is_running
    assert case.service.start_recovery(application)
    await case.service._recovery_task
    assert case.service.get_progress(case.job.id).sent_count == 2


@pytest.mark.asyncio
async def test_dispatcher_failure_closes_unscheduled_coroutine(recovery):
    import inspect
    captured = []

    def create_task(coroutine, **kwargs):
        captured.append(coroutine)
        raise RuntimeError("Synthetic dispatcher failure")

    application = SimpleNamespace(bot=recovery.bot,create_task=create_task)
    assert not recovery.service.start_recovery(application)
    assert not recovery.service.is_running
    assert inspect.getcoroutinestate(captured[0]) == inspect.CORO_CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError,asyncio.CancelledError])
async def test_guarded_recovery_worker_releases_operation_lock_after_failure(recovery, failure):
    case = recovery
    scheduler = SchedulerService(case.db,case.booking)
    application = SimpleNamespace(bot=case.bot,create_task=lambda coroutine, **kw: asyncio.create_task(coroutine))
    reached = asyncio.Event()

    async def worker():
        async with scheduler._client_operation():
            assert scheduler._active_client_operations == 1
            reached.set()
            raise failure("Synthetic worker failure")

    assert case.service.start_recovery(application,worker=worker)
    task = case.service._recovery_task
    with pytest.raises(failure):
        await task
    assert reached.is_set()
    assert scheduler._active_client_operations == 0
    assert not scheduler._client_data_lock.locked()
    assert not case.service.is_running
    assert not case.service._scheduled
    assert case.service.start_recovery(application)
    await case.service._recovery_task
    assert case.service.get_progress(case.job.id).sent_count == 2


@pytest.mark.asyncio
async def test_scheduler_job_dispatches_quickly_and_retains_deletion_guard_in_worker(recovery):
    case = recovery
    scheduler = SchedulerService(case.db,case.booking)
    reached, release = asyncio.Event(),asyncio.Event()

    async def send(**kwargs):
        reached.set()
        await release.wait()

    case.bot.send_message.side_effect = send
    application = SimpleNamespace(bot=case.bot,bot_data={"broadcast_service":case.service},
        create_task=lambda coroutine, **kw: asyncio.create_task(coroutine))
    context = SimpleNamespace(bot=case.bot,application=application)
    assert await asyncio.wait_for(scheduler.recover_broadcasts(context),1)
    task = case.service._recovery_task
    try:
        await asyncio.wait_for(reached.wait(),3)
        assert scheduler._active_client_operations == 1
        assert case.service.is_running
        assert not await asyncio.wait_for(scheduler.recover_broadcasts(context),1)
    finally:
        release.set()
        await asyncio.wait_for(task,3)
    assert scheduler._active_client_operations == 0
    assert not case.service.is_running


def test_main_registers_bounded_broadcast_dispatch_job():
    import ast
    from pathlib import Path
    from unittest.mock import AsyncMock
    from appointment_bot.admin_alerts import observed_job
    module = ast.parse((Path(__file__).parents[1] / "appointment_bot" / "main.py").read_text(encoding="utf-8"))
    matching = []
    for node in ast.walk(module):
        if not isinstance(node,ast.Call) or not isinstance(node.func,ast.Attribute) or node.func.attr != "run_repeating":
            continue
        keywords = {item.arg:item.value for item in node.keywords}
        name = keywords.get("name")
        if isinstance(name,ast.Constant) and name.value == "broadcast_recovery":
            matching.append((node,keywords))
    assert len(matching) == 1
    node,keywords = matching[0]
    callback = AsyncMock()
    registered = eval(compile(ast.Expression(node.args[0]), "broadcast-job-callback", "eval"), {
        "scheduler_service": SimpleNamespace(recover_broadcasts=callback), "observed_job": observed_job,
    })
    assert registered.__wrapped__ is callback
    assert ast.literal_eval(keywords["interval"]) == 30
    assert ast.literal_eval(keywords["first"]) == 15
    assert ast.literal_eval(keywords["job_kwargs"]) == {"max_instances":1,"coalesce":True}
