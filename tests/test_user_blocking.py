"""Access restrictions: real SQLite, admin confirmations and background isolation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import _clone_scenario_database
from telegram.error import BadRequest
from telegram import Update, User
from telegram.ext import Application, ApplicationHandlerStop, TypeHandler

from appointment_bot.access_control import UserAccessRepository, build_access_handler, AccessChangedError
from appointment_bot.broadcast_service import BroadcastService
from appointment_bot.client_admin import ClientAdminRepository, ClientDeletionBusyError
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_schema import LATEST_REVISION
from appointment_bot.database_models import Client, RecurringBooking, BlockedUser, PendingRecurringOperation
from appointment_bot.handlers import admin_access_handlers as handlers
from appointment_bot.handlers.constants import UD_ADMIN_ACCESS, UD_ADMIN_CLIENTS_VIEW, UD_ADMIN_SECTION
from appointment_bot.repositories import ClientRepository, RecurringBookingRepository, DatabaseOperationError
from appointment_bot.scheduler import SchedulerService

TARGET = 900123


@pytest.fixture
def db(tmp_path, migrated_scenario_template):
    database = _clone_scenario_database(migrated_scenario_template, tmp_path / "blocks.sqlite3")
    with database.get_session() as session:
        session.add_all([
            Client(chat_id=TARGET, name="Клиент", reminder_hours=3),
            Client(chat_id=TARGET + 1, name="Другой", reminder_hours=3),
            RecurringBooking(chat_id=TARGET, day_of_week=2, time="10:00"),
        ])
        session.commit()
    yield database
    database.engine.dispose()


def set_block(db, blocked=True, expected=False):
    with db.get_session() as session:
        UserAccessRepository(session).set_blocked(TARGET, blocked, expected=expected, actor=settings.ADMIN_IDS[0])


def is_blocked(db):
    with db.get_session() as session:
        return UserAccessRepository(session).is_blocked(TARGET)


def scenario(db, *, callback=None, admin=True, private=True, args=None):
    user_id = settings.ADMIN_IDS[0] if admin else TARGET
    message = SimpleNamespace(text="/block", reply_text=AsyncMock())
    query = SimpleNamespace(data=callback, message=message, answer=AsyncMock(), edit_message_text=AsyncMock()) if callback else None
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=user_id if private else -1, type="private" if private else "group"),
        effective_message=message, message=message if not query else None, callback_query=query,
    )
    context = SimpleNamespace(
        args=args if args is not None else [str(TARGET)], user_data={},
        bot_data={"db": db, "scheduler_service": SchedulerService(db, AsyncMock()),
                  "broadcast_service": BroadcastService(db)},
        application=SimpleNamespace(user_data={TARGET: {"old_confirmation": "token"}}),
    )
    return update, context


def test_block_persists_after_restart_and_profile_deletion(db):
    set_block(db)
    with db.get_session() as session:
        ClientRepository(session).delete_all_user_data(TARGET)
    other = Database(str(db.engine.url))
    try:
        other.migrate()
        with other.get_session() as session:
            repo = UserAccessRepository(session)
            assert repo.is_blocked(TARGET)
            assert repo.page(0)[2] == [(TARGET, None)]
        set_block(other, False, True)
        assert not is_blocked(other)
    finally:
        other.engine.dispose()


def test_purge_preserves_access_restrictions(db):
    set_block(db)
    with db.get_session() as session:
        snapshot = ClientAdminRepository(session).snapshot()
    with db.get_session() as session:
        ClientAdminRepository(session).delete_confirmed(snapshot)
        assert session.query(Client).count() == 0
        assert UserAccessRepository(session).is_blocked(TARGET)


def test_block_excludes_background_candidates_without_deleting_profile_or_rule(db):
    set_block(db)
    with db.get_session() as session:
        assert ClientRepository(session).get_all_chat_ids() == [TARGET + 1]
        assert ClientRepository(session).get_users_with_reminders() == [(TARGET + 1, 3)]
        assert RecurringBookingRepository(session).get_candidates() == []
        assert RecurringBookingRepository(session).get_by_chat_id(TARGET) is not None
        assert ClientRepository(session).get_by_id(TARGET) is not None
    set_block(db, False, True)
    with db.get_session() as session:
        assert len(RecurringBookingRepository(session).get_candidates()) == 1


@pytest.mark.parametrize("callback", [None, "booking_confirm:12345678"])
@pytest.mark.parametrize("delivery_fails", [False, True])
@pytest.mark.asyncio
async def test_guard_rejects_blocked_commands_and_old_buttons(db, callback, delivery_fails):
    set_block(db)
    update, context = scenario(db, callback=callback, admin=False)
    context.user_data["preview"] = "old"
    send = update.callback_query.answer if callback else update.message.reply_text
    if delivery_fails:
        send.side_effect = BadRequest("message expired")
    with pytest.raises(ApplicationHandlerStop):
        await build_access_handler(db).callback(update, context)
    assert context.user_data == {}
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_guard_database_failure_is_fail_closed(db, mocker):
    update, context = scenario(db, admin=False)
    mocker.patch.object(UserAccessRepository, "is_blocked", side_effect=DatabaseOperationError("db unavailable"))
    with pytest.raises(ApplicationHandlerStop):
        await build_access_handler(db).callback(update, context)
    assert "Попробуйте" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [None, "booking_confirm:synthetic"])
@pytest.mark.parametrize("database_fails", [False, True])
async def test_access_guard_propagates_task_cancellation(db, mocker, callback, database_fails):
    if database_fails:
        mocker.patch.object(UserAccessRepository, "is_blocked", side_effect=DatabaseOperationError("Synthetic"))
    else:
        set_block(db)
    update, context = scenario(db, callback=callback, admin=False)
    send = update.callback_query.answer if callback else update.message.reply_text
    started = asyncio.Event()

    async def hung_delivery(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    send.side_effect = hung_delivery
    task = asyncio.create_task(build_access_handler(db).callback(update, context))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert task.cancelled()
        send.assert_awaited_once()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_unexpected_access_notice_error_still_stops_handlers(db):
    set_block(db)
    update, context = scenario(db, admin=False)
    update.message.reply_text.side_effect = RuntimeError("Synthetic delivery failure")
    with pytest.raises(ApplicationHandlerStop):
        await build_access_handler(db).callback(update, context)
    assert is_blocked(db)


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.asyncio
async def test_guard_allows_unblocked_users_and_admins(db, admin):
    update, context = scenario(db, admin=admin)
    await build_access_handler(db).callback(update, context)
    update.message.reply_text.assert_not_awaited()


@pytest.mark.parametrize("admin,private", [(False, True), (True, False)])
@pytest.mark.asyncio
async def test_admin_access_controls_deny_unauthorized_requests(db, admin, private):
    update, context = scenario(db, admin=admin, private=private)
    await handlers.manage_access(update, context)
    assert UD_ADMIN_ACCESS not in context.user_data
    assert not is_blocked(db)


@pytest.mark.asyncio
async def test_admin_confirm_and_unblock_are_one_time_actions(db):
    update, context = scenario(db)
    await handlers.manage_access(update, context)
    assert not is_blocked(db)
    token = context.user_data[UD_ADMIN_ACCESS]["token"]
    confirm, _ = scenario(db, callback=f"admin_access:confirm:{token}")
    await handlers.manage_access(confirm, context)
    assert is_blocked(db)
    assert context.application.user_data[TARGET] == {}
    await handlers.manage_access(confirm, context)
    assert "устарело" in confirm.callback_query.edit_message_text.await_args.args[0]
    unblock, _ = scenario(db, callback=f"admin_access:unblock:{TARGET}")
    await handlers.manage_access(unblock, context)
    token = context.user_data[UD_ADMIN_ACCESS]["token"]
    confirm.callback_query.data = f"admin_access:confirm:{token}"
    await handlers.manage_access(confirm, context)
    assert not is_blocked(db)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["confirm", "cancel"])
async def test_client_list_access_action_returns_to_same_page_with_updated_buttons(db, action):
    from appointment_bot.handlers import admin_panel_handlers as panel
    with db.get_session() as session:
        session.add_all([Client(chat_id=TARGET - index, name=f"Клиент {index}") for index in range(1, 6)])
        session.commit()
    update, context = scenario(db, callback=f"admin_access:block:{TARGET}")
    _, markup = handlers._load_page(db, 1, context, manage=True)
    row = next(row for row in markup.inline_keyboard if row[-1].callback_data == f"admin_access:block:{TARGET}")
    assert len(row) == 2 and row[0].text == "🗑 6. Клиент"
    assert row[0].callback_data.endswith(f":{TARGET}")
    await panel.access_callback(update, context)
    token = context.user_data[UD_ADMIN_ACCESS]["token"]
    assert not is_blocked(db)
    update.callback_query.data = f"admin_access:{action}:{token}"
    await panel.access_callback(update, context)
    assert is_blocked(db) == (action == "confirm")
    assert context.user_data[UD_ADMIN_CLIENTS_VIEW]["page"] == 1
    assert context.user_data[UD_ADMIN_SECTION] == "clients"
    assert UD_ADMIN_ACCESS not in context.user_data
    message = update.callback_query.edit_message_text.await_args
    assert "Страница 2 из 2" in message.args[0]
    assert "Telegram:" not in message.args[0] and "Напоминания:" not in message.args[0]
    buttons = message.kwargs["reply_markup"].inline_keyboard
    expected_action = "unblock" if action == "confirm" else "block"
    assert any(button.callback_data == f"admin_access:{expected_action}:{TARGET}" for row in buttons for button in row)
    assert any(button.callback_data == "admin_panel:clients" for row in buttons for button in row)


@pytest.mark.asyncio
async def test_successful_block_is_not_reported_as_failed_if_list_refresh_fails(db, mocker):
    update, context = scenario(db, callback=f"admin_access:block:{TARGET}")
    handlers._load_page(db, 0, context, manage=True)
    await handlers.manage_access(update, context)
    token = context.user_data[UD_ADMIN_ACCESS]["token"]
    mocker.patch.object(handlers, "_load_page", side_effect=DatabaseOperationError("db unavailable"))
    update.callback_query.data = f"admin_access:confirm:{token}"
    await handlers.manage_access(update, context)
    assert is_blocked(db)
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert f"Пользователь {TARGET} заблокирован" in text
    assert "Не удалось обновить список" in text
    assert UD_ADMIN_ACCESS not in context.user_data


@pytest.mark.asyncio
async def test_read_only_database_view_cancels_pending_access_change(db):
    update, context = scenario(db, callback=f"admin_access:block:{TARGET}")
    handlers._load_page(db, 0, context, manage=True)
    await handlers.manage_access(update, context)
    token = context.user_data[UD_ADMIN_ACCESS]["token"]
    handlers._load_page(db, 0, context)
    update.callback_query.data = f"admin_access:confirm:{token}"
    await handlers.manage_access(update, context)
    assert not is_blocked(db)
    assert "устарело" in update.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.parametrize("case", ["expired", "wrong_token", "cancel", "changed"])
@pytest.mark.asyncio
async def test_invalid_or_cancelled_confirmation_does_not_change_access(db, case):
    update, context = scenario(db)
    await handlers.manage_access(update, context)
    token = context.user_data[UD_ADMIN_ACCESS]["token"]
    if case == "expired":
        context.user_data[UD_ADMIN_ACCESS]["expires"] = 0
    if case == "wrong_token":
        token = "f" * 16
    if case == "changed":
        set_block(db)
    action = "cancel" if case == "cancel" else "confirm"
    update, _ = scenario(db, callback=f"admin_access:{action}:{token}")
    await handlers.manage_access(update, context)
    assert is_blocked(db) == (case == "changed")


@pytest.mark.parametrize("target", [0, -10, 2**63, settings.ADMIN_IDS[0]])
def test_repository_cannot_block_admin_or_invalid_id(db, target):
    with db.get_session() as session:
        with pytest.raises(ValueError):
            UserAccessRepository(session).set_blocked(target, True, expected=False, actor=settings.ADMIN_IDS[0])


@pytest.mark.parametrize("busy", ["job", "lock", "broadcast_running", "broadcast_pending",
                                  "cancellation", "replacement"])
@pytest.mark.asyncio
async def test_access_change_cannot_race_with_background_or_broadcast(db, busy):
    scheduler = SchedulerService(db, AsyncMock())
    broadcast = BroadcastService(db)
    if busy == "job":
        scheduler._active_client_operations = 1
    elif busy == "lock":
        await scheduler._client_data_lock.acquire()
    elif busy == "broadcast_running":
        await broadcast._run_lock.acquire()
    elif busy in {"cancellation", "replacement"}:
        with db.get_session() as session:
            session.add(PendingRecurringOperation(chat_id=TARGET, kind=busy, payload="{}"))
            session.commit()
    else:
        broadcast.create(settings.ADMIN_IDS[0], "Тест")
    with pytest.raises(ClientDeletionBusyError):
        await scheduler.set_user_blocked(TARGET, True, expected=False,
                                         actor=settings.ADMIN_IDS[0], broadcast_service=broadcast)
    assert not is_blocked(db)


@pytest.mark.asyncio
async def test_broadcast_does_not_include_blocked_client(db):
    set_block(db)
    service = BroadcastService(db, delay_seconds=0)
    broadcast = service.create(settings.ADMIN_IDS[0], "Тест")
    bot = SimpleNamespace(send_message=AsyncMock())
    await service.run(broadcast.id, bot)
    assert TARGET not in [call.kwargs.get("chat_id", call.args[0] if call.args else None)
                          for call in bot.send_message.await_args_list]


def test_migration_upgrades_existing_database_without_losing_profiles(tmp_path):
    from appointment_bot.migrations import upgrade_database, current_revision
    db = Database(f"sqlite:///{(tmp_path / 'previous.sqlite3').as_posix()}")
    try:
        upgrade_database(db.engine, "0003_recurring_booking_skips")
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO clients (chat_id, name) VALUES (?, ?)", (TARGET, "Существующий"),
            )
        db.migrate()
        assert current_revision(db.engine) == LATEST_REVISION
        with db.get_session() as session:
            assert session.query(Client).one().name == "Существующий"
            assert session.query(BlockedUser).count() == 0
    finally:
        db.engine.dispose()


@pytest.mark.asyncio
async def test_blocks_panel_button_handles_database_failure(db, mocker):
    from appointment_bot.handlers import admin_panel_handlers as panel
    update, context = scenario(db)
    update.message.text = panel.BLOCKS
    mocker.patch.object(UserAccessRepository, "page", side_effect=DatabaseOperationError("Повторите позже"))
    await panel.dispatch(update, context)
    assert "Повторите позже" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_real_application_stops_all_handler_groups_for_blocked_update(db, mocker):
    app = Application.builder().token("123:unit-test-token").job_queue(None).build()
    app._initialized = True
    app.bot._bot_user = User(123, "Бот", is_bot=True, username="unit_test_bot")
    mocker.patch.object(type(app.bot), "send_message", new_callable=AsyncMock)
    next_handler = AsyncMock()
    later_handler = AsyncMock()
    app.add_handler(build_access_handler(db), group=-100)
    app.add_handler(TypeHandler(Update, next_handler), group=0)
    app.add_handler(TypeHandler(Update, later_handler), group=1)
    update = Update.de_json({
        "update_id": 1,
        "message": {"message_id": 1, "date": 1, "text": "/start",
                    "chat": {"id": TARGET, "type": "private"},
                    "from": {"id": TARGET, "is_bot": False, "first_name": "Клиент"}},
    }, app.bot)
    set_block(db)
    await app.process_update(update)
    next_handler.assert_not_awaited()
    later_handler.assert_not_awaited()
    set_block(db, False, True)
    await app.process_update(update)
    next_handler.assert_awaited_once()
    later_handler.assert_awaited_once()
