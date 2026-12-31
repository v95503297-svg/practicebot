"""Удаление клиентов проверяется только на временных SQLite-базах."""

import sqlite3
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import _clone_scenario_database

from appointment_bot.backups import BackupError, DatabaseBackupService, validate_database
from appointment_bot.broadcast_service import BroadcastService
from appointment_bot.config import settings
from appointment_bot.database import Client, ClientRepository, DatabaseOperationError, RecurringBookingRepository
from appointment_bot.database_models import (
    BlockedUser, Broadcast, BroadcastRecipient, RecurringBooking, RecurringBookingNotice,
    RecurringBookingSkip, SentReminder, SessionAttendance,
)
from appointment_bot.handlers import admin_clients_handlers as handlers, constants as c
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from appointment_bot.client_admin import ClientDeletionBusyError

CLIENT_TABLES = (Client, RecurringBooking, RecurringBookingNotice, RecurringBookingSkip, SentReminder, BroadcastRecipient)


@pytest.fixture
def scenario(tmp_path, migrated_scenario_template):
    path = tmp_path / "clients.sqlite3"
    db = _clone_scenario_database(migrated_scenario_template, path)
    admin = settings.ADMIN_IDS[0]
    session = db.get_session()
    try:
        for chat_id in (admin, 2001, 2002):
            ClientRepository(session).save(Client(chat_id=chat_id, name=f"Клиент {chat_id}", reminder_hours=3))
            rule = RecurringBookingRepository(session).create_or_update(chat_id, 1, "12:00")
            session.add_all([
                RecurringBookingNotice(subscription_id=rule.id, target_date="2030-01-01", reason="occupied"),
                RecurringBookingSkip(subscription_id=rule.id, target_date="2030-01-08"),
                SentReminder(event_id=f"event-{chat_id}", chat_id=chat_id, reminder_hours=3),
            ])
            session.commit()
        broadcast = Broadcast(admin_chat_id=admin, message_text="Архив рассылки", status="completed")
        session.add(broadcast)
        session.flush()
        session.add_all([BroadcastRecipient(broadcast_id=broadcast.id, chat_id=chat_id, status="sent")
                         for chat_id in (admin, 2001, 2002)])
        session.commit()
    finally:
        session.close()
    backup = DatabaseBackupService(path, tmp_path / "backups")
    broadcast_service = BroadcastService(db)
    scheduler = SchedulerService(db=db, booking_service=BookingService(), backup_service=backup)
    user_data = {}
    cached_client = {c.UD_NAME: "Клиент 2001", c.UD_BOOKING_CONFIRM_TOKEN: "deadbeef"}
    application_data = {admin: user_data, 2001: cached_client, 2002: {c.UD_NAME: "Клиент 2002"}}
    application = SimpleNamespace(user_data=application_data, drop_user_data=lambda chat_id: application_data.pop(chat_id, None))
    context = SimpleNamespace(
        args=[], user_data=user_data, application=application,
        bot_data={"scheduler_service": scheduler, "broadcast_service": broadcast_service},
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(data="", message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=admin), effective_chat=SimpleNamespace(id=admin, type="private"),
        message=message, callback_query=None,
    )
    yield SimpleNamespace(db=db, path=path, backup=backup, scheduler=scheduler, broadcast=broadcast_service,
                          context=context, update=update, query=query, message=message, admin=admin, cached_client=cached_client)
    db.engine.dispose()


def _counts(s):
    session = s.db.get_session()
    try:
        return tuple(session.query(model).count() for model in CLIENT_TABLES)
    finally:
        session.close()


async def _click(s, data):
    s.update.message, s.update.callback_query = None, s.query
    s.query.data = data
    await handlers.list_clients(s.update, s.context, db=s.db)


async def _request(s, target=2001):
    s.update.message, s.update.callback_query = s.message, None
    await handlers.list_clients(s.update, s.context, db=s.db, manage=True)
    token = s.context.user_data[c.UD_ADMIN_CLIENTS_VIEW]["token"]
    action = f"delete:{token}:{target}" if target is not None else f"purge:{token}"
    await _click(s, "admin_clients:" + action)
    return s.context.user_data[c.UD_ADMIN_CLIENT_DELETE]["token"]


async def _confirm(s, token=None):
    token = token or s.context.user_data[c.UD_ADMIN_CLIENT_DELETE]["token"]
    await _click(s, f"admin_clients:confirm:{token}")


@pytest.mark.asyncio
async def test_single_delete_removes_only_target_and_dependencies_after_backup(scenario):
    s = scenario
    token = await _request(s)
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    assert not list(s.backup.backup_directory.glob("*.sqlite3"))
    assert "Google Calendar останутся" in s.query.edit_message_text.await_args.args[0]
    await _confirm(s, token)
    assert _counts(s) == (2, 2, 2, 2, 2, 2)
    assert not s.cached_client and 2001 not in s.context.application.user_data
    assert s.context.application.user_data[2002][c.UD_NAME] == "Клиент 2002"
    backups = list(s.backup.backup_directory.glob("*.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as connection:
        assert connection.execute("SELECT count(*) FROM clients").fetchone()[0] == 3
    assert "Удалено клиентов: 1" in s.query.edit_message_text.await_args.args[0]
    assert "Telegram:" not in s.query.edit_message_text.await_args.args[0]
    assert "⚙️ Удаление и блокировка" in s.query.edit_message_text.await_args.args[0]
    await _confirm(s, token)
    assert _counts(s) == (2, 2, 2, 2, 2, 2)
    assert len(list(s.backup.backup_directory.glob("*.sqlite3"))) == 1


@pytest.mark.asyncio
async def test_clear_all_requires_second_confirmation_and_preserves_schema_and_broadcast_history(scenario):
    s = scenario
    first_token = await _request(s, target=None)
    await _confirm(s, first_token)  # Попытка пропустить второе подтверждение.
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    first_token = await _request(s, target=None)
    await _click(s, f"admin_clients:next:{first_token}")
    second_token = s.context.user_data[c.UD_ADMIN_CLIENT_DELETE]["token"]
    assert second_token != first_token
    assert "Последнее подтверждение" in s.query.edit_message_text.await_args.args[0]
    await _confirm(s, second_token)
    assert _counts(s) == (0, 0, 0, 0, 0, 0)
    validate_database(s.path)
    session = s.db.get_session()
    try:
        assert session.query(Broadcast).one().message_text == "Архив рассылки"
    finally:
        session.close()
    assert s.admin in settings.ADMIN_IDS  # Права администратора не хранятся в профиле.


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [2001, None])
async def test_cancel_makes_no_changes(scenario, target):
    s = scenario
    token = await _request(s, target)
    await _click(s, f"admin_clients:cancel:{token}")
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    assert "Удаление отменено" in s.query.edit_message_text.await_args.args[0]
    await _confirm(s, token)
    assert _counts(s) == (3, 3, 3, 3, 3, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new_client", "profile", "rule"])
async def test_changed_database_invalidates_bulk_confirmation(scenario, change):
    s = scenario
    token = await _request(s, target=None)
    await _click(s, f"admin_clients:next:{token}")
    session = s.db.get_session()
    try:
        if change == "new_client":
            ClientRepository(session).save(Client(chat_id=9999, name="Новый клиент"))
        elif change == "profile":
            client = session.get(Client, 2001)
            client.name = "Новое имя"
            session.commit()
        else:
            RecurringBookingRepository(session).create_or_update(2001, 2, "14:00")
    finally:
        session.close()
    counts = _counts(s)
    await _confirm(s)
    assert _counts(s) == counts
    assert "Данные не удалены" in s.query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_database_changed_during_backup_is_checked_again(scenario, mocker):
    s = scenario
    token = await _request(s)
    original = s.backup.create_backup
    def changed_backup():
        result = original()
        with sqlite3.connect(s.path) as connection:
            connection.execute("UPDATE clients SET name = 'Changed' WHERE chat_id = 2001")
        return result
    mocker.patch.object(s.backup, "create_backup", side_effect=changed_backup)
    await _confirm(s, token)
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    assert "Данные не удалены" in s.query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_backup_failure_stops_deletion(scenario, mocker):
    s = scenario
    token = await _request(s)
    mocker.patch.object(s.backup, "create_backup", side_effect=BackupError("failed verification"))
    await _confirm(s, token)
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    assert "Резервная копия не создана" in s.query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_partial_sql_failure_rolls_back_every_related_table(scenario):
    s = scenario
    with sqlite3.connect(s.path) as connection:
        connection.execute("CREATE TRIGGER deny_delete BEFORE DELETE ON clients BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    token = await _request(s)
    await _confirm(s, token)
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    assert "Изменения базы не сохранены" in s.query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["scheduler", "broadcast", "pending_broadcast"])
async def test_background_work_blocks_deletion(scenario, busy):
    s = scenario
    token = await _request(s)
    lock = None
    if busy == "pending_broadcast":
        s.broadcast.create(s.admin, "Pending")
    else:
        lock = s.scheduler._client_data_lock if busy == "scheduler" else s.broadcast._run_lock
        await lock.acquire()
    try:
        await _confirm(s, token)
        assert _counts(s)[:5] == (3, 3, 3, 3, 3)
        assert "Удаление не начато" in s.query.edit_message_text.await_args.args[0]
        assert not list(s.backup.backup_directory.glob("*.sqlite3"))
    finally:
        if lock:
            lock.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["expired", "non_admin", "group", "new_list"])
async def test_stale_or_unauthorized_confirmation_cannot_delete(scenario, invalid):
    s = scenario
    token = await _request(s)
    if invalid == "expired":
        s.context.user_data[c.UD_ADMIN_CLIENT_DELETE]["expires"] = 0
    elif invalid == "non_admin":
        s.update.effective_user.id = 4444
        s.update.effective_chat.id = 4444
    elif invalid == "group":
        s.update.effective_chat.type = "group"
    else:
        await _click(s, "admin_clients:page:0")
    await _confirm(s, token)
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    assert not list(s.backup.backup_directory.glob("*.sqlite3"))


@pytest.mark.asyncio
async def test_list_buttons_are_short_and_cannot_target_unlisted_client(scenario):
    s = scenario
    await handlers.list_clients(s.update, s.context, db=s.db, manage=True)
    markup = s.message.reply_text.await_args.kwargs["reply_markup"]
    assert all(len(button.callback_data.encode()) <= 64 for row in markup.inline_keyboard for button in row)
    token = s.context.user_data[c.UD_ADMIN_CLIENTS_VIEW]["token"]
    await _click(s, f"admin_clients:delete:{token}:99999999")
    assert c.UD_ADMIN_CLIENT_DELETE not in s.context.user_data
    assert _counts(s) == (3, 3, 3, 3, 3, 3)


@pytest.mark.asyncio
async def test_switching_to_read_only_invalidates_delete_buttons(scenario):
    s = scenario
    await handlers.list_clients(s.update, s.context, db=s.db, manage=True)
    token = s.context.user_data[c.UD_ADMIN_CLIENTS_VIEW]["token"]
    await _click(s, "admin_clients:page:0")
    await _click(s, f"admin_clients:delete:{token}:2001")
    assert c.UD_ADMIN_CLIENT_DELETE not in s.context.user_data
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
    assert not list(s.backup.backup_directory.glob("*.sqlite3"))


@pytest.mark.asyncio
async def test_cancel_delete_returns_to_management_not_detailed_database(scenario):
    s = scenario
    token = await _request(s)
    await _click(s, f"admin_clients:cancel:{token}")
    text = s.query.edit_message_text.await_args.args[0]
    assert "Удаление отменено" in text and "⚙️ Удаление и блокировка" in text
    assert "Telegram:" not in text and "Напоминания:" not in text
    assert s.context.user_data[c.UD_ADMIN_CLIENTS_VIEW]["manage"] is True
    assert _counts(s) == (3, 3, 3, 3, 3, 3)


@pytest.mark.asyncio
async def test_background_jobs_still_run_in_parallel_but_block_deletion(scenario, mocker):
    s = scenario
    entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    async def reminder(_context):
        entered[0].set()
        await release.wait()
    async def recurring(_context):
        entered[1].set()
        await release.wait()
    mocker.patch.object(s.scheduler._reminders, "check_and_send_reminders", side_effect=reminder)
    mocker.patch.object(s.scheduler._recurring, "process_recurring_bookings", side_effect=recurring)
    tasks = [asyncio.create_task(s.scheduler.check_and_send_reminders(s.context)),
             asyncio.create_task(s.scheduler.process_recurring_bookings(s.context))]
    try:
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered)), timeout=2)
        assert s.scheduler._active_client_operations == 2
        with pytest.raises(ClientDeletionBusyError):
            await s.scheduler.delete_client_profiles(None, s.broadcast)
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert s.scheduler._active_client_operations == 0


@pytest.mark.asyncio
async def test_failed_background_job_releases_deletion_guard(scenario, mocker):
    s = scenario
    mocker.patch.object(s.scheduler._reminders, "check_and_send_reminders", side_effect=RuntimeError("job failed"))
    with pytest.raises(RuntimeError):
        await s.scheduler.check_and_send_reminders(s.context)
    assert s.scheduler._active_client_operations == 0
    assert not s.scheduler._client_data_lock.locked()


def _seed_attendance(s):
    """Both active marks and cleared version guards are private client data."""
    rows = (("target-marked", 2001, 1), ("target-cleared", 2001, 0),
            ("other-client", 2002, 1), ("alter-no-owner", None, 1), ("orphan", 9999, 1))
    with s.db.get_session() as session:
        session.add(BlockedUser(chat_id=2001, blocked_by=s.admin))
        for index, (event_id, chat_id, no_show) in enumerate(rows, 1):
            session.add(SessionAttendance(
                calendar_key="synthetic-calendar", event_id=event_id,
                start_iso="2030-01-01T09:00:00.000000+00:00",
                end_iso="2030-01-01T10:00:00.000000+00:00",
                identity=f"{index:064x}", no_show=no_show, version=f"{index:032x}",
                marked_by=s.admin, marked_at=1, chat_id=chat_id,
            ))
        session.commit()


def _attendance_rows(s):
    with s.db.get_session() as session:
        return {(row.calendar_key, row.event_id):
                tuple(getattr(row, column.name) for column in SessionAttendance.__table__.columns)
                for row in session.query(SessionAttendance).all()}


@pytest.mark.asyncio
@pytest.mark.parametrize("deletion", ["self", "admin"])
async def test_targeted_deletion_removes_only_owned_attendance_marks_and_cleared_guards(scenario, deletion):
    s = scenario
    _seed_attendance(s)
    expected = {key: row for key, row in _attendance_rows(s).items()
                if key not in {("synthetic-calendar", "target-marked"),
                               ("synthetic-calendar", "target-cleared")}}
    if deletion == "self":
        with s.db.get_session() as session:
            assert ClientRepository(session).delete_all_user_data(2001)
    else:
        await _confirm(s, await _request(s))
        backup = next(s.backup.backup_directory.glob("*.sqlite3"))
        with sqlite3.connect(backup) as connection:
            assert connection.execute("SELECT count(*) FROM session_attendance").fetchone()[0] == 5
    assert _attendance_rows(s) == expected
    with s.db.get_session() as session:
        assert session.get(Client, 2001) is None
        assert session.get(Client, 2002) is not None
        assert session.get(BlockedUser, 2001) is not None


@pytest.mark.asyncio
async def test_full_admin_deletion_purges_attendance_including_alter_orphans_and_cleared_marks(scenario):
    s = scenario
    _seed_attendance(s)
    first_token = await _request(s, target=None)
    await _click(s, f"admin_clients:next:{first_token}")
    await _confirm(s)
    assert _attendance_rows(s) == {}
    assert _counts(s) == (0, 0, 0, 0, 0, 0)
    with s.db.get_session() as session:
        assert session.get(BlockedUser, 2001) is not None
        assert session.query(Broadcast).count() == 1
    backup = next(s.backup.backup_directory.glob("*.sqlite3"))
    with sqlite3.connect(backup) as connection:
        assert connection.execute("SELECT count(*) FROM session_attendance").fetchone()[0] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["backup", "admin-sql", "self-sql"])
async def test_failed_deletion_preserves_every_attendance_row(scenario, mocker, failure):
    s = scenario
    _seed_attendance(s)
    before = _attendance_rows(s)
    if failure == "backup":
        mocker.patch.object(s.backup, "create_backup", side_effect=BackupError("verification failed"))
    else:
        with sqlite3.connect(s.path) as connection:
            connection.execute("CREATE TRIGGER deny_delete BEFORE DELETE ON clients "
                               "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    if failure == "self-sql":
        with s.db.get_session() as session:
            with pytest.raises(DatabaseOperationError):
                ClientRepository(session).delete_all_user_data(2001)
    else:
        await _confirm(s, await _request(s))
    assert _attendance_rows(s) == before
    assert _counts(s) == (3, 3, 3, 3, 3, 3)
