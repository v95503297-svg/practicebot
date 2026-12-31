"""Self-deletion, backup and in-flight delivery use real temporary storage."""

import asyncio
import datetime as dt
import sqlite3
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event as sql_event
from telegram.error import BadRequest, TimedOut

from appointment_bot.backups import BackupError, DatabaseBackupService, validate_database
from appointment_bot import google_calendar_client as transport, google_calendar_services as calendar
from appointment_bot.broadcast_service import BroadcastService
from appointment_bot.client_admin import ClientDeletionBusyError
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import (
    BlockedUser, BroadcastRecipient, Client, PendingRecurringOperation, PendingReschedule, RecurringPause, SentReminder,
)
from appointment_bot.handlers import constants as c, profile_deletion_handlers as profile
from appointment_bot.handlers.states import State
from appointment_bot.repositories import ClientRepository, DatabaseOperationError, SentReminderRepository
from appointment_bot.scheduler import SchedulerService
from appointment_bot.google_calendar_services import CalendarServiceError, CalendarWriteUncertainError


@pytest.fixture
def runtime(booking_scenario, tmp_path):
    scenario = booking_scenario
    source = Path(scenario.db.engine.url.database)
    backup = DatabaseBackupService(source, tmp_path / "profile-backups")
    broadcast = BroadcastService(scenario.db, delay_seconds=0)
    scheduler = SchedulerService(scenario.db, scenario.booking, backup_service=backup)
    return NS(**vars(scenario), backup=backup, broadcast=broadcast, scheduler=scheduler)


def exists(runtime, chat_id=101):
    with runtime.db.get_session() as session:
        return session.get(Client, chat_id) is not None


def due_event():
    return {"id": "synthetic-due", "start": {
        "dateTime": (dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(minutes=10)).isoformat(),
    }}


async def delete(runtime, *, all=False):
    return await runtime.scheduler.delete_user_profile(
        101, delete_calendar_appointments=all, broadcast_service=runtime.broadcast,
    )


def deletion_dialog(runtime):
    query = NS(data="delete_confirm:all:deadbeef", message=object(), answer=AsyncMock(), edit_message_text=AsyncMock())
    context = NS(bot=runtime.bot, bot_data={"scheduler_service": runtime.scheduler, "broadcast_service": runtime.broadcast},
                 user_data={c.UD_PROFILE_DELETE_TOKEN: "deadbeef", c.UD_NAME: "Synthetic cached name"})
    update = NS(callback_query=query, effective_chat=NS(id=101, type="private"), effective_user=NS(id=101))
    return query, context, update


@pytest.mark.asyncio
async def test_database_only_keeps_calendar_and_block_but_purges_broadcast_recipients(runtime):
    r = runtime
    r.calendar.add_slot("existing")
    assert await r.booking.book_appointment(
        user_name="Synthetic", chat_id=101, telegram_contact=None, slot_info=r.calendar.slot("existing"),
    )
    original_event = dict(r.calendar.events["existing"])
    writes_before = list(r.calendar.writes)
    broadcast = r.broadcast.create(settings.ADMIN_IDS[0], "Synthetic old broadcast")
    r.broadcast.cancel(broadcast.id)
    with r.db.get_session() as session:
        session.add(BlockedUser(chat_id=101, blocked_by=settings.ADMIN_IDS[0]))
        session.commit()
        assert SentReminderRepository(session).mark_sent("existing", 101, 0.25)
    assert await delete(r) == (True, 0)
    assert r.calendar.events["existing"] == original_event
    assert r.calendar.writes == writes_before
    with r.db.get_session() as session:
        assert session.get(BlockedUser, 101) is not None
        assert session.query(BroadcastRecipient).filter_by(chat_id=101).count() == 0
        assert session.query(BroadcastRecipient).filter_by(chat_id=202).count() == 1
        assert session.query(SentReminder).filter_by(chat_id=101).count() == 0
        session.add(Client(chat_id=101, name="Registered again"))
        session.commit()
    await r.broadcast.run(broadcast.id, r.bot)
    r.bot.send_message.assert_not_awaited()
    backups = list(r.backup.backup_directory.glob("*.sqlite3"))
    assert len(backups) == 1
    validate_database(backups[0])
    with sqlite3.connect(backups[0]) as connection:
        assert connection.execute("SELECT COUNT(*) FROM clients WHERE chat_id=101").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM broadcast_recipients WHERE chat_id=101").fetchone() == (1,)


@pytest.mark.asyncio
async def test_explicit_all_preserves_legacy_future_cancel_and_past_delete_after_verified_backup(runtime, mocker):
    r = runtime
    r.calendar.add_slot("future")
    assert await r.booking.book_appointment(
        user_name="Synthetic", chat_id=101, telegram_contact=None, slot_info=r.calendar.slot("future"),
    )
    r.calendar.add_slot("past", days=-2)
    r.calendar.events["past"].update(
        summary="Клиент записан: Synthetic", extendedProperties={"private": {"telegram_chat_id": "101"}},
    )
    phases = []

    async def verified_before_write(*args, **kwargs):
        backups = list(r.backup.backup_directory.glob("*.sqlite3"))
        assert len(backups) == 1
        validate_database(backups[0])
        assert exists(r), "Calendar work precedes profile commit"
        phases.append("write")

    async def delete_past(event_id, expected_etag):
        await verified_before_write()
        assert event_id == "past" and expected_etag == r.calendar.events["past"]["etag"]
        del r.calendar.events["past"]
        return True

    r.calendar.before_write = verified_before_write
    # DELETE's gateway contract has dedicated tests; this harness accepts GET/PUT.
    deletion = mocker.patch("appointment_bot.google_calendar_services.delete_event", side_effect=delete_past)
    assert await delete(r, all=True) == (True, 2)
    assert phases == ["write", "write"]
    deletion.assert_awaited_once()
    assert "past" not in r.calendar.events
    assert r.calendar.events["future"]["summary"] == settings.FREE_SLOT_SUMMARY
    assert not exists(r)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["foreign", "missing_owner", "missing_etag"])
async def test_past_delete_without_ownership_or_version_retains_profile_and_dialog_cache(runtime, mocker, invalid):
    r = runtime
    past = r.calendar.add_slot("past", days=-2)
    past.update(summary="Клиент записан: Synthetic",
                extendedProperties={"private": {"telegram_chat_id": "101"}})
    if invalid == "foreign":
        past["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif invalid == "missing_owner":
        past.pop("extendedProperties")
    else:
        past.pop("etag")
    mocker.patch.object(calendar, "get_all_user_appointments", new=AsyncMock(return_value=[past]))
    deletion = mocker.patch.object(calendar, "delete_event", new_callable=AsyncMock)
    query, context, update = deletion_dialog(r)

    assert await profile.handle_delete_confirmation(
        update, context, db=r.db, booking_service=r.booking,
    ) == State.EDIT_INFO_MENU
    assert exists(r) and exists(r, 202)
    assert context.user_data[c.UD_NAME] == "Synthetic cached name"
    assert c.UD_PROFILE_DELETE_TOKEN not in context.user_data
    assert "Удаление данных остановлено" in query.edit_message_text.await_args.args[0]
    deletion.assert_not_awaited()
    assert not r.calendar.writes and not r.scheduler._client_data_lock.locked()
    assert len(list(r.backup.backup_directory.glob("*.sqlite3"))) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["changed", "uncertain"])
async def test_past_delete_conflict_or_uncertainty_preserves_profile_without_replay(runtime, mocker, failure):
    r = runtime
    past = r.calendar.add_slot("past", days=-2)
    past.update(summary="Клиент записан: Synthetic",
                extendedProperties={"private": {"telegram_chat_id": "101"}})
    r.calendar.events["past"] = deepcopy(past)
    mocker.patch.object(calendar, "get_all_user_appointments", new=AsyncMock(return_value=[deepcopy(past)]))
    request = httpx.Request("DELETE", "https://example.invalid/events/past")
    client = NS(
        delete=AsyncMock(side_effect=httpx.ReadTimeout("synthetic lost response", request=request))
        if failure == "uncertain" else
        AsyncMock(return_value=httpx.Response(412, request=request)),
        get=AsyncMock(return_value=httpx.Response(
            200, request=httpx.Request("GET", "https://example.invalid/events/past"), json=past,
        )),
    )
    mocker.patch.object(transport, "get_http_client", return_value=client)
    expected_error = (calendar.CalendarWriteUncertainError if failure == "uncertain"
                      else calendar.CalendarConflictError)

    with pytest.raises(expected_error):
        await delete(r, all=True)
    assert exists(r) and r.calendar.events["past"] == past
    assert not r.scheduler._client_data_lock.locked()
    client.delete.assert_awaited_once()
    assert client.delete.await_args.kwargs["headers"]["If-Match"] == past["etag"]
    assert client.get.await_count == (1 if failure == "uncertain" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["pending_broadcast", "pending_reschedule", "releasing_pause",
                                   "recurring_cancellation", "recurring_replacement"])
async def test_durable_inflight_guards_precede_backup_and_calendar(runtime, mocker, guard):
    r = runtime
    if guard == "pending_broadcast":
        r.broadcast.create(settings.ADMIN_IDS[0], "Still pending")
    else:
        row = (PendingRecurringOperation(chat_id=101, kind=guard.removeprefix("recurring_"), payload="{}")
               if guard.startswith("recurring_") else
               PendingReschedule(chat_id=101, payload="{}") if guard == "pending_reschedule" else
               RecurringPause(chat_id=101, rule_id=7, rule_day=0, rule_time="12:00",
                              from_on="2030-01-01", resume_on="2030-01-08", operation="a" * 32,
                              phase="releasing", payload="{}"))
        with r.db.get_session() as session:
            session.add(row)
            session.commit()
    backup = mocker.spy(r.backup, "create_backup")
    cancel = mocker.patch.object(r.booking, "cancel_all_user_appointments", new_callable=AsyncMock)
    with pytest.raises(ClientDeletionBusyError):
        await delete(r, all=True)
    assert exists(r)
    assert not r.calendar.requests
    backup.assert_not_called()
    cancel.assert_not_awaited()
    assert not r.scheduler._client_data_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "wrong_database", "invalid", "io", "not_fresh"])
async def test_backup_failure_stops_all_before_calendar_or_profile_mutation(runtime, mocker, failure):
    r = runtime
    cancel = mocker.patch.object(r.booking, "cancel_all_user_appointments", new_callable=AsyncMock)
    if failure == "missing":
        r.scheduler.backup_service = None
    elif failure == "wrong_database":
        r.backup.source_path = r.backup.source_path.parent / "other.sqlite3"
    elif failure == "not_fresh":
        mocker.patch.object(r.backup, "create_backup", return_value=NS(created=False))
    else:
        mocker.patch.object(r.backup, "create_backup", side_effect=(
            BackupError("private verification detail") if failure == "invalid" else OSError("private path")))
    with pytest.raises(BackupError):
        await delete(r, all=True)
    assert exists(r)
    cancel.assert_not_awaited()
    assert not r.calendar.requests
    assert not r.scheduler._client_data_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reschedule", "cancellation", "replacement"])
async def test_backup_yield_rechecks_pending_operations_before_calendar(runtime, mocker, kind):
    r = runtime
    original_backup = r.backup.create_backup

    def backup_and_start_transfer():
        result = original_backup()
        with r.db.get_session() as session:
            session.add(PendingReschedule(chat_id=101, payload="{}") if kind == "reschedule" else
                        PendingRecurringOperation(chat_id=101, kind=kind, payload="{}"))
            session.commit()
        return result

    mocker.patch.object(r.backup, "create_backup", side_effect=backup_and_start_transfer)
    cancel = mocker.patch.object(r.booking, "cancel_all_user_appointments", new_callable=AsyncMock)
    with pytest.raises(ClientDeletionBusyError):
        await delete(r, all=True)
    assert exists(r)
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_inflight_broadcast_blocks_deletion_even_after_cancel(runtime):
    r = runtime
    reached, release = asyncio.Event(), asyncio.Event()

    async def send(*args, **kwargs):
        if kwargs.get("chat_id") == 101:
            reached.set()
            await release.wait()

    r.bot.send_message.side_effect = send
    broadcast = r.broadcast.create(settings.ADMIN_IDS[0], "Synthetic pending broadcast")
    task = asyncio.create_task(r.broadcast.run(broadcast.id, r.bot))
    try:
        await asyncio.wait_for(reached.wait(), 3)
        r.broadcast.cancel(broadcast.id)
        with pytest.raises(ClientDeletionBusyError):
            await delete(r, all=True)
        assert exists(r)
        assert not list(r.backup.backup_directory.glob("*.sqlite3"))
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    assert await delete(r) == (True, 0)
    with r.db.get_session() as session:
        assert session.query(BroadcastRecipient).filter_by(chat_id=101).count() == 0
        session.add(Client(chat_id=101, name="Registered again"))
        session.commit()
    r.bot.send_message.reset_mock()
    await r.broadcast.run(broadcast.id, r.bot)
    r.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_inflight_reminder_finishes_before_delete_cleans_receipt(runtime, mocker):
    r = runtime
    reached, release = asyncio.Event(), asyncio.Event()

    async def send(*args, **kwargs):
        reached.set()
        await release.wait()

    r.bot.send_message.side_effect = send
    mocker.patch("appointment_bot.scheduler_reminders.gc_services.get_user_appointments_batch",
                 AsyncMock(return_value={101: [due_event()]}))
    task = asyncio.create_task(r.scheduler.check_and_send_reminders(r.context))
    try:
        await asyncio.wait_for(reached.wait(), 3)
        with pytest.raises(ClientDeletionBusyError):
            await delete(r)
        assert exists(r)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    with r.db.get_session() as session:
        assert session.query(SentReminder).filter_by(chat_id=101).count() == 1
    assert await delete(r) == (True, 0)
    with r.db.get_session() as session:
        assert session.query(SentReminder).filter_by(chat_id=101).count() == 0
    assert r.scheduler._active_client_operations == 0


@pytest.mark.asyncio
async def test_direct_reminder_completion_cannot_recreate_deleted_profile_metadata(runtime):
    r = runtime
    reached, release = asyncio.Event(), asyncio.Event()

    async def send(*args, **kwargs):
        reached.set()
        await release.wait()

    r.bot.send_message.side_effect = send
    keys = {}
    task = asyncio.create_task(r.scheduler._reminders._send_reminder(r.context, 101, (3,), due_event(), keys))
    try:
        await asyncio.wait_for(reached.wait(), 3)
        with r.db.get_session() as session:
            assert ClientRepository(session).delete_all_user_data(101)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    assert not exists(r)
    assert not keys
    with r.db.get_session() as session:
        assert session.query(SentReminder).count() == 0


@pytest.mark.asyncio
async def test_receipt_requires_existing_client_atomically_and_preserves_fractional_keys(runtime):
    r = runtime
    statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sql_event.listen(r.db.engine, "before_cursor_execute", record)
    try:
        with r.db.get_session() as session:
            repository = SentReminderRepository(session)
            assert not repository.mark_sent("missing", 303, 0.25)
            assert repository.mark_sent("short", 101, 0.25)
            assert repository.mark_sent("long", 101, 24)
            inserts = list(statements)
            assert repository.get_sent_keys(["short", "long"]) == {("short", 101, 0.25), ("long", 101, 24)}
            assert repository.was_sent("short", 101, 0.25)
            with pytest.raises(DatabaseOperationError):
                repository.mark_sent("short", 101, 0.25)
    finally:
        sql_event.remove(r.db.engine, "before_cursor_execute", record)
    assert len(inserts) == 3
    assert all(sql.lstrip().upper().startswith("INSERT") and "EXISTS" in sql.upper() for sql in inserts)


@pytest.mark.asyncio
async def test_background_job_waits_for_self_deletion_then_observes_no_profile(runtime, mocker):
    r = runtime
    reached, release = asyncio.Event(), asyncio.Event()
    observed = []

    async def cancel(chat_id):
        assert list(r.backup.backup_directory.glob("*.sqlite3"))
        reached.set()
        await release.wait()
        return 2

    async def waitlist_scan():
        observed.append(exists(r))

    mocker.patch.object(r.booking, "cancel_all_user_appointments", side_effect=cancel)
    r.scheduler.waitlist = NS(scan=waitlist_scan)
    removal = asyncio.create_task(delete(r, all=True))
    await asyncio.wait_for(reached.wait(), 3)
    scan = asyncio.create_task(r.scheduler.scan_waitlist(r.context))
    try:
        await asyncio.sleep(0)
        assert not scan.done() and not observed
    finally:
        release.set()
        assert await asyncio.wait_for(removal, 3) == (True, 2)
        await asyncio.wait_for(scan, 3)
    assert observed == [False]
    assert r.scheduler._active_client_operations == 0


@pytest.mark.asyncio
async def test_deletion_transaction_rolls_back_recipient_cleanup_on_failure(runtime):
    r = runtime
    broadcast = r.broadcast.create(settings.ADMIN_IDS[0], "Synthetic terminal broadcast")
    r.broadcast.cancel(broadcast.id)
    with r.db.engine.begin() as connection:
        connection.exec_driver_sql("CREATE TRIGGER prevent_delete BEFORE DELETE ON clients BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
    with pytest.raises(DatabaseOperationError):
        await delete(r)
    with r.db.get_session() as session:
        assert session.get(Client, 101) is not None
        assert session.query(BroadcastRecipient).filter_by(chat_id=101).count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), CalendarWriteUncertainError("unknown"), CalendarServiceError("unavailable")])
async def test_cancelled_or_uncertain_calendar_work_preserves_profile_and_releases_lock(runtime, mocker, error):
    r = runtime
    backup = mocker.spy(r.backup, "create_backup")
    mocker.patch.object(r.booking, "cancel_all_user_appointments", new_callable=AsyncMock, side_effect=error)
    with pytest.raises(type(error)):
        await delete(r, all=True)
    assert exists(r)
    backup.assert_called_once()
    assert not r.scheduler._client_data_lock.locked()
    assert r.scheduler._active_client_operations == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_coordinator", [False, True])
async def test_deletion_dialog_fails_closed_and_retains_cache_if_safe_deletion_unavailable(runtime, mocker, missing_coordinator):
    r = runtime
    query, context, update = deletion_dialog(r)
    cancel = mocker.patch.object(r.booking, "cancel_all_user_appointments", new_callable=AsyncMock)
    if missing_coordinator:
        context.bot_data.pop("scheduler_service")
    else:
        mocker.patch.object(r.backup, "create_backup", side_effect=BackupError("PRIVATE PATH"))
    assert await profile.handle_delete_confirmation(update, context, db=r.db, booking_service=r.booking) == State.EDIT_INFO_MENU
    assert exists(r)
    assert context.user_data[c.UD_NAME] == "Synthetic cached name"
    assert c.UD_PROFILE_DELETE_TOKEN not in context.user_data
    assert "PRIVATE" not in query.edit_message_text.await_args.args[0]
    assert not r.calendar.requests
    cancel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [BadRequest("old query"), TimedOut()])
async def test_telegram_failure_after_delete_never_replays_backup_or_cancel(runtime, mocker, error):
    r = runtime
    backup = mocker.spy(r.backup, "create_backup")
    cancel = mocker.patch.object(r.booking, "cancel_all_user_appointments", new_callable=AsyncMock, return_value=1)
    query, context, update = deletion_dialog(r)
    query.answer.side_effect = query.edit_message_text.side_effect = error
    r.bot.send_message.side_effect = error
    with pytest.raises(type(error)):
        await profile.handle_delete_confirmation(update, context, db=r.db, booking_service=r.booking)
    assert not exists(r)
    assert not set(c.PROFILE_KEYS).intersection(context.user_data)
    query.answer.side_effect = query.edit_message_text.side_effect = r.bot.send_message.side_effect = None
    assert await profile.handle_delete_confirmation(update, context, db=r.db, booking_service=r.booking) == State.CHOOSING
    backup.assert_called_once()
    cancel.assert_awaited_once_with(101)
