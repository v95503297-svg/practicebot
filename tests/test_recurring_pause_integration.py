"""Pause boundaries through real scheduler, booking, storage and Calendar HTTP."""

import asyncio
import datetime as dt
import json
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import scheduler_recurring
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import Client, RecurringBooking, RecurringPause
from appointment_bot.handlers import constants as c, profile_deletion_handlers
from appointment_bot.repositories import ClientRepository, DatabaseOperationError, RecurringBookingRepository
from appointment_bot.rescheduling import RescheduleRejected
from appointment_bot.scheduler import PauseRejected, SchedulerService
from appointment_bot.services import BookingService


def add_rule(scenario):
    day = (scenario.calendar.today + dt.timedelta(days=2)).weekday()
    with scenario.db.get_session() as session:
        rule = RecurringBookingRepository(session).create_or_update(101, day, "12:00")
        return rule.id, day


def save_pause(scenario, rule_id, day, phase="active"):
    with scenario.db.get_session() as session:
        session.add(RecurringPause(
            chat_id=101, rule_id=rule_id, rule_day=day, rule_time="12:00",
            from_on=scenario.calendar.today.isoformat(),
            resume_on=(scenario.calendar.today + dt.timedelta(days=16)).isoformat(),
            operation="a" * 32, phase=phase,
            payload=json.dumps({"version": 1, "targets": [], "preserved": []}),
        ))
        session.commit()


async def book(scenario, event_id, owner, **kwargs):
    assert await scenario.booking.book_appointment(
        user_name="Synthetic client", chat_id=owner, telegram_contact=None,
        slot_info=scenario.calendar.slot(event_id), **kwargs,
    )


@pytest.mark.asyncio
async def test_pause_restart_release_to_other_client_and_plan_after_resume(booking_scenario, monkeypatch):
    seed_completed_meeting(booking_scenario, 202)
    scenario = booking_scenario
    clock = count(0, 2)
    monkeypatch.setattr(scheduler_recurring, "time", SimpleNamespace(monotonic=clock.__next__))
    rule_id, _ = add_rule(scenario)
    for name, days in [("manual", 2), ("automatic", 9), ("resume", 16), ("foreign", 23)]:
        scenario.calendar.add_slot(name, days=days)
    await book(scenario, "manual", 101)
    await book(scenario, "automatic", 101, recurring_subscription_id=rule_id)
    await book(scenario, "foreign", 202)
    scheduler = SchedulerService(scenario.db, scenario.booking)
    resume = scenario.calendar.today + dt.timedelta(days=16)
    preview = await scheduler.preview_recurring_pause(101, resume)
    assert [item["id"] for item in preview["targets"]] == ["automatic"]
    assert [item["id"] for item in preview["preserved"]] == ["manual"]
    result = await scheduler.apply_recurring_pause(101, preview)
    assert result["cancelled"] == 1

    reopened = Database(str(scenario.db.engine.url))
    try:
        restarted = SchedulerService(reopened, BookingService())
        await restarted.process_recurring_bookings(scenario.context)
        assert scenario.calendar.events["automatic"]["summary"] == settings.FREE_SLOT_SUMMARY
        assert scenario.calendar.events["resume"]["extendedProperties"]["private"]["telegram_chat_id"] == "101"
        assert scenario.calendar.events["foreign"]["extendedProperties"]["private"]["telegram_chat_id"] == "202"
        # The released event is genuinely bookable by another ordinary client.
        await book(scenario, "automatic", 202)
        before = list(scenario.calendar.writes)
        await restarted.process_recurring_bookings(scenario.context)
        assert scenario.calendar.writes == before
        assert scenario.calendar.events["automatic"]["extendedProperties"]["private"]["telegram_chat_id"] == "202"
        with reopened.get_session() as session:
            assert session.get(RecurringBooking, rule_id) is not None
            assert session.get(RecurringPause, 101).operation == result["operation"]
    finally:
        reopened.engine.dispose()


def test_real_rule_change_invalidates_pause_even_after_aba_return(booking_scenario):
    scenario = booking_scenario
    rule_id, day = add_rule(scenario)
    save_pause(scenario, rule_id, day)
    with scenario.db.get_session() as session:
        repo = RecurringBookingRepository(session)
        assert repo.create_or_update(101, day, "12:00").id == rule_id
        assert session.get(RecurringPause, 101) is not None
        repo.create_or_update(101, day, "13:00")
        repo.create_or_update(101, day, "12:00")
        assert session.get(RecurringPause, 101) is None


@pytest.mark.parametrize("operation", ["delete_rule", "delete_profile", "change_rule"])
@pytest.mark.parametrize("phase", ["active", "review", "releasing"])
def test_profile_rule_cleanup_preserves_unfinished_journal(booking_scenario, operation, phase):
    scenario = booking_scenario
    rule_id, day = add_rule(scenario)
    save_pause(scenario, rule_id, day, phase)
    with scenario.db.get_session() as session:
        def mutate():
            if operation == "delete_profile":
                return ClientRepository(session).delete_all_user_data(101)
            repo = RecurringBookingRepository(session)
            if operation == "delete_rule":
                return repo.delete_by_chat_id(101)
            return repo.create_or_update(101, day, "13:00")

        if phase == "releasing":
            with pytest.raises(DatabaseOperationError):
                mutate()
            assert session.get(RecurringPause, 101).phase == "releasing"
            assert session.get(RecurringBooking, rule_id).time == "12:00"
            assert session.get(Client, 101) is not None
        else:
            mutate()
            assert session.get(RecurringPause, 101) is None
    assert not scenario.calendar.writes


@pytest.mark.asyncio
async def test_replacement_guard_runs_before_booking_new_slot(booking_scenario):
    scenario = booking_scenario
    rule_id, day = add_rule(scenario)
    save_pause(scenario, rule_id, day, "releasing")
    scenario.calendar.add_slot("replacement", days=2, hour=13)
    with pytest.raises(DatabaseOperationError):
        await scenario.recurring.replace_subscription_and_book(
            101, day, "13:00", "Synthetic", None, scenario.calendar.slot("replacement"),
        )
    assert not scenario.calendar.writes


@pytest.mark.asyncio
async def test_releasing_pause_defers_new_reschedule_before_calendar_io(booking_scenario):
    scenario = booking_scenario
    rule_id, day = add_rule(scenario)
    save_pause(scenario, rule_id, day, "releasing")
    with pytest.raises(RescheduleRejected, match="перерыва"):
        await scenario.reschedule.start(101, {"id": "source"}, {})
    assert not scenario.calendar.requests
    assert scenario.reschedule.pending(101) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["all", "db_only"])
async def test_profile_deletion_guard_precedes_calendar_cancellation(booking_scenario, action):
    scenario = booking_scenario
    rule_id, day = add_rule(scenario)
    save_pause(scenario, rule_id, day, "releasing")
    token = "confirmed-token"
    query = SimpleNamespace(
        data=f"delete_confirm:{action}:{token}", message=object(),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=101))
    context = SimpleNamespace(user_data={c.UD_PROFILE_DELETE_TOKEN: token}, bot_data={
        "scheduler_service": SchedulerService(scenario.db, scenario.booking),
        "broadcast_service": SimpleNamespace(is_running=False),
    }, bot=scenario.bot)
    await profile_deletion_handlers.handle_delete_confirmation(
        update, context, db=scenario.db, booking_service=scenario.booking,
    )
    assert "перерыва" in query.edit_message_text.await_args.args[0]
    assert not scenario.calendar.requests
    with scenario.db.get_session() as session:
        assert session.get(Client, 101) is not None
        assert session.get(RecurringPause, 101).phase == "releasing"


@pytest.mark.asyncio
async def test_pause_facade_waits_for_recurring_write_then_holds_user_lock(booking_scenario, monkeypatch):
    scenario = booking_scenario
    scheduler = SchedulerService(scenario.db, scenario.booking)
    reached = asyncio.Event()

    async def apply(chat_id, preview):
        assert scheduler._recurring._processing_lock.locked()
        assert scenario.booking._get_user_operation_lock(chat_id).locked()
        reached.set()
        return {"phase": "active"}

    monkeypatch.setattr(scheduler.pauses, "apply", apply)
    async with scheduler._recurring._processing_lock:
        task = asyncio.create_task(scheduler.apply_recurring_pause(101, {}))
        await asyncio.sleep(0)
        assert not reached.is_set()
    assert await asyncio.wait_for(task, timeout=2) == {"phase": "active"}
    assert scheduler._active_client_operations == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["operation", "lock"])
async def test_recovery_does_not_interleave_with_existing_client_operation(booking_scenario, monkeypatch, busy):
    scheduler = SchedulerService(booking_scenario.db, booking_scenario.booking)
    scheduler._pause_recovery_cursor = 500
    pending = AsyncMock()
    monkeypatch.setattr(scheduler.pauses, "pending_ids", pending)
    guard = scheduler._client_operation() if busy == "operation" else scheduler._client_data_lock
    async with guard:
        await scheduler.recover_recurring_pauses(booking_scenario.context)
    pending.assert_not_called()
    assert scheduler._pause_recovery_cursor == 500


def recovery_pauses(db, ids):
    with db.get_session() as session:
        session.add_all([RecurringPause(
            chat_id=chat_id, rule_id=chat_id, rule_day=1, rule_time="12:00",
            from_on="2030-01-01", resume_on="2030-02-01", operation=f"{chat_id:032x}",
            phase="releasing", payload=json.dumps({"version": 1, "targets": [], "preserved": []}),
        ) for chat_id in ids])
        session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["retry_error", "corrupt_journal"])
async def test_pause_recovery_reaches_beyond_first_hundred_persistent_failures(booking_scenario, monkeypatch,
                                                                           caplog, failure):
    scenario = booking_scenario
    recovery_pauses(scenario.db, range(1000, 1105))
    if failure == "corrupt_journal":
        with scenario.db.get_session() as session:
            session.query(RecurringPause).filter(RecurringPause.chat_id < 1100).update(
                {"payload": "{PRIVATE_DAMAGED_JOURNAL"}, synchronize_session=False,
            )
            session.commit()
    scheduler = SchedulerService(scenario.db, scenario.booking)
    pages, recovered = [], []
    original_pending = scheduler.pauses.pending_ids

    def pending(**kwargs):
        assert kwargs["limit"] == 10
        ids = original_pending(**kwargs)
        pages.append(ids)
        return ids

    async def retry(chat_id, operation):
        assert scheduler._client_data_lock.locked()
        assert scheduler._recurring._processing_lock.locked()
        assert scenario.booking._get_user_operation_lock(chat_id).locked()
        if chat_id < 1100:
            raise PauseRejected("PRIVATE_PERSISTENT_FAILURE")
        with scenario.db.get_session() as session:
            session.get(RecurringPause, chat_id).phase = "active"
            session.commit()
        recovered.append(chat_id)

    monkeypatch.setattr(scheduler.pauses, "pending_ids", pending)
    monkeypatch.setattr(scheduler.pauses, "retry", retry)
    for _ in range(11):
        await scheduler.recover_recurring_pauses(scenario.context)
    assert pages == [list(range(first, min(first + 10, 1105))) for first in range(1000, 1105, 10)]
    assert recovered == list(range(1100, 1105))
    assert original_pending() == list(range(1000, 1100))
    with scenario.db.get_session() as session:
        assert session.query(RecurringPause).count() == 105
        if failure == "corrupt_journal":
            assert session.get(RecurringPause, 1000).payload == "{PRIVATE_DAMAGED_JOURNAL"
    await scheduler.recover_recurring_pauses(scenario.context)
    assert pages[-2:] == [[], list(range(1000, 1010))]
    assert "PRIVATE" not in caplog.text
    assert not scenario.calendar.requests


@pytest.mark.asyncio
async def test_pause_recovery_reads_changed_queue_wraps_resets_and_restarts(booking_scenario, monkeypatch):
    scenario = booking_scenario
    recovery_pauses(scenario.db, range(1000, 1012))
    scheduler = SchedulerService(scenario.db, scenario.booking)
    retry = AsyncMock()
    monkeypatch.setattr(scheduler.pauses, "retry", retry)

    async def run(expected):
        retry.reset_mock()
        await scheduler.recover_recurring_pauses(scenario.context)
        assert [call.args[0] for call in retry.await_args_list] == expected

    await run(list(range(1000, 1010)))
    # A new process needs no saved cursor: persisted journals remain eligible.
    restarted = SchedulerService(scenario.db, scenario.booking)
    fresh_retry = AsyncMock()
    monkeypatch.setattr(restarted.pauses, "retry", fresh_retry)
    await restarted.recover_recurring_pauses(scenario.context)
    assert [call.args[0] for call in fresh_retry.await_args_list] == list(range(1000, 1010))
    with scenario.db.get_session() as session:
        session.delete(session.get(RecurringPause, 1010))
        session.get(RecurringPause, 1011).phase = "active"
        session.commit()
    recovery_pauses(scenario.db, [990, 1020])
    await run([1020])
    await run([990, *range(1000, 1009)])
    await run([1009, 1020])
    with scenario.db.get_session() as session:
        session.query(RecurringPause).delete(synchronize_session=False)
        session.commit()
    await run([])
    assert scheduler._pause_recovery_cursor is None
    recovery_pauses(scenario.db, [500])
    await run([500])
    assert not scenario.calendar.requests


@pytest.mark.asyncio
async def test_cancelled_pause_recovery_retries_current_item_and_releases_locks(booking_scenario, monkeypatch):
    scenario = booking_scenario
    recovery_pauses(scenario.db, range(1000, 1012))
    scheduler = SchedulerService(scenario.db, scenario.booking)
    entered = asyncio.Event()
    attempts = []

    async def retry(chat_id, operation):
        attempts.append(chat_id)
        if chat_id == 1003:
            entered.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(scheduler.pauses, "retry", retry)
    task = asyncio.create_task(scheduler.recover_recurring_pauses(scenario.context))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert attempts == [1000, 1001, 1002, 1003]
    assert scheduler._pause_recovery_cursor == 1002
    assert not scheduler._client_data_lock.locked()
    assert not scheduler._recurring._processing_lock.locked()
    assert not scenario.booking._get_user_operation_lock(1003).locked()
    recovered = AsyncMock()
    monkeypatch.setattr(scheduler.pauses, "retry", recovered)
    await scheduler.recover_recurring_pauses(scenario.context)
    assert [call.args[0] for call in recovered.await_args_list] == list(range(1003, 1012))
    assert scheduler.pauses.pending_ids() == list(range(1000, 1012))
    assert not scenario.calendar.requests
