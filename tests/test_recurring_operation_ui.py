"""Incomplete recurring operations remain clearly pending in user navigation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy.exc import OperationalError
from telegram.ext import ApplicationHandlerStop
from telegram.error import TimedOut

from appointment_bot.database_models import PendingRecurringOperation
from appointment_bot.handlers import cancellation_handlers, reschedule_handlers, subscription_handlers
from appointment_bot.handlers.states import State
from appointment_bot.handlers import constants as c
from appointment_bot.recurring_cancellation import RecurringCancellationPending
from appointment_bot.repositories import DatabaseOperationError
from test_admin_client_card_dialogs import card_ui, cancel_preview  # noqa: F401
from test_admin_client_search import latest_output, search_ui  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


@pytest.fixture
def journal_db(tmp_path, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "ui.sqlite3")
    yield db
    db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cancellation", "replacement"])
@pytest.mark.parametrize("callback", [False, True])
async def test_global_guard_blocks_pending_recurring_user_actions(journal_db, kind, callback):
    with journal_db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=123, kind=kind, payload='{"private":"not for the reply"}'))
        session.commit()
    message = SimpleNamespace(text="Мои записи", reply_text=AsyncMock())
    query = SimpleNamespace(data="booking:confirm", answer=AsyncMock()) if callback else None
    update = SimpleNamespace(effective_user=SimpleNamespace(id=123), callback_query=query, effective_message=message)
    guard = reschedule_handlers.build_pending_reschedule_guard(journal_db).callback
    with pytest.raises(ApplicationHandlerStop):
        await guard(update, SimpleNamespace())
    reply = query.answer if callback else message.reply_text
    reply.assert_awaited_once()
    assert "ещё проверяется" in reply.call_args.args[0]
    assert "private" not in reply.call_args.args[0]
    update.effective_user.id = 456
    await guard(update, SimpleNamespace())
    assert reply.await_count == 1


@pytest.mark.asyncio
async def test_pending_recurring_journal_does_not_block_readonly_video_invitation(journal_db):
    with journal_db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=123, kind="replacement", payload="{}"))
        session.commit()
    query = SimpleNamespace(data="session_link:open", answer=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=123), callback_query=query, effective_message=None)
    await reschedule_handlers.build_pending_reschedule_guard(journal_db).callback(update, SimpleNamespace())
    query.answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["/review", "admin_card:review:token", "admin_card:confirm_review:token", "admin_card:card:token"])
@pytest.mark.parametrize("identity,allowed", [("admin", True), ("client", False), ("group", False), ("wrong_chat", False)])
async def test_review_guard_exemption_is_only_for_private_therapist(journal_db, monkeypatch, action, identity, allowed):
    monkeypatch.setattr(reschedule_handlers.settings, "ADMIN_IDS", [123])
    user_id = 456 if identity == "client" else 123
    with journal_db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=user_id, kind="replacement", payload='{"phase":"review"}'))
        session.commit()
    message = SimpleNamespace(text=action, reply_text=AsyncMock())
    query = SimpleNamespace(data=action, answer=AsyncMock()) if not action.startswith("/") else None
    chat = SimpleNamespace(id=-10 if identity in {"group", "wrong_chat"} else user_id,
                           type="group" if identity == "group" else "private")
    update = SimpleNamespace(effective_user=SimpleNamespace(id=user_id), effective_chat=chat,
                             callback_query=query, effective_message=message)
    callback = reschedule_handlers.build_pending_reschedule_guard(journal_db).callback
    if allowed:
        await callback(update, SimpleNamespace())
        message.reply_text.assert_not_awaited()
        if query:
            query.answer.assert_not_awaited()
    else:
        with pytest.raises(ApplicationHandlerStop):
            await callback(update, SimpleNamespace())


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["admin_card:book:token", "admin_card:confirm_cancel:token", "admin_card:confirm_move:token", "subscription:confirm:token"])
async def test_own_pending_review_does_not_allow_other_administrator_mutations(journal_db, monkeypatch, action):
    monkeypatch.setattr(reschedule_handlers.settings, "ADMIN_IDS", [123])
    with journal_db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=123, kind="replacement", payload='{"phase":"review"}'))
        session.commit()
    query = SimpleNamespace(data=action, answer=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=123), effective_chat=SimpleNamespace(id=123, type="private"),
                             callback_query=query, effective_message=None)
    with pytest.raises(ApplicationHandlerStop):
        await reschedule_handlers.build_pending_reschedule_guard(journal_db).callback(update, SimpleNamespace())


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [None, "", " ", "\t\n"])
@pytest.mark.parametrize("pending", [False, True])
async def test_empty_administrator_message_preserves_pending_guard(journal_db, monkeypatch, text, pending):
    monkeypatch.setattr(reschedule_handlers.settings, "ADMIN_IDS", [123])
    if pending:
        with journal_db.get_session() as session:
            session.add(PendingRecurringOperation(chat_id=123, kind="replacement", payload='{"phase":"review"}'))
            session.commit()
    update = SimpleNamespace(effective_user=SimpleNamespace(id=123), effective_chat=SimpleNamespace(id=123, type="private"),
                             callback_query=None, effective_message=SimpleNamespace(text=text, reply_text=AsyncMock()))
    guard = reschedule_handlers.build_pending_reschedule_guard(journal_db).callback
    if pending:
        with pytest.raises(ApplicationHandlerStop):
            await guard(update, SimpleNamespace())
    else:
        await guard(update, SimpleNamespace())
        update.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [("pending", "ещё проверяется"), ("review", "проверки терапевтом"),
                                            ("unchanged", "Прежнее расписание сохранено"),
                                            ("unknown", "Не повторяйте")])
async def test_incomplete_or_unchanged_replacement_is_never_announced_as_success(monkeypatch, status, expected):
    finish = AsyncMock(return_value=State.CHOOSING)
    refresh = Mock(side_effect=AssertionError("unfinished rule must not trigger new recurring creation"))
    monkeypatch.setattr(subscription_handlers, "_finish_sub_flow", finish)
    monkeypatch.setattr(subscription_handlers, "_schedule_recurring_refresh", refresh)
    service = SimpleNamespace(notify_admin_of_new_booking=AsyncMock(), notify_admin_of_cancellation=AsyncMock())
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123))
    result = SimpleNamespace(status=status, cancelled_old_appointments=2, notification_key="synthetic")
    context = SimpleNamespace(bot_data={})
    assert await subscription_handlers._report_sub_creation(update, context, service, {}, result, {}) == State.CHOOSING
    assert expected in finish.call_args.args[2]
    assert "✅" not in finish.call_args.args[2]
    service.notify_admin_of_new_booking.assert_not_awaited()
    service.notify_admin_of_cancellation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [True, False])
async def test_final_non_success_outbox_ack_requires_delivered_result(monkeypatch, delivered):
    finish = AsyncMock(return_value=State.CHOOSING, side_effect=None if delivered else TimedOut())
    monkeypatch.setattr(subscription_handlers, "_finish_sub_flow", finish)
    notifications = SimpleNamespace(acknowledge=Mock())
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123))
    context = SimpleNamespace(bot_data={"notifications": notifications})
    result = SimpleNamespace(status="review", notification_key="synthetic-review")
    if delivered:
        await subscription_handlers._report_sub_creation(update, context, None, {}, result, {})
        notifications.acknowledge.assert_called_once_with("synthetic-review")
    else:
        with pytest.raises(TimedOut):
            await subscription_handlers._report_sub_creation(update, context, None, {}, result, {})
        notifications.acknowledge.assert_not_called()


@pytest.mark.asyncio
async def test_durable_success_does_not_duplicate_therapist_notifications(monkeypatch):
    monkeypatch.setattr(subscription_handlers, "_schedule_recurring_refresh", Mock())
    monkeypatch.setattr(subscription_handlers.common_utils, "clear_user_conversation_data", Mock())
    notifications = SimpleNamespace(acknowledge=Mock())
    context = SimpleNamespace(bot_data={"notifications": notifications}, user_data={c.UD_NAME: "Тест"},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123))
    service = SimpleNamespace(notify_admin_of_new_booking=AsyncMock(), notify_admin_of_cancellation=AsyncMock())
    result = SimpleNamespace(status="success", notification_key="synthetic-success", cancelled_old_appointments=3)
    await subscription_handlers._report_sub_creation(
        update, context, service, {"date": "2030-01-10", "time": "12:00"}, result, {},
    )
    service.notify_admin_of_new_booking.assert_not_awaited()
    service.notify_admin_of_cancellation.assert_not_awaited()
    notifications.acknowledge.assert_called_once_with("synthetic-success")
    assert "✅" in context.bot.send_message.call_args_list[0].args[1]


PENDING_CANCELLATION_MESSAGES = (
    "Отмена ещё проверяется. Бот завершит её автоматически; повторять действие не нужно.",
    "Отмена требует проверки терапевтом. Повторять действие не нужно.",
)


@pytest.mark.parametrize("message", PENDING_CANCELLATION_MESSAGES)
def test_client_sees_recovery_notice_instead_of_retry_prompt(message):
    assert cancellation_handlers._cancellation_error_message(RecurringCancellationPending(message), 123) == message


@pytest.mark.asyncio
@pytest.mark.parametrize("message", PENDING_CANCELLATION_MESSAGES)
async def test_admin_sees_pending_cancellation_notice_and_old_confirmation_cannot_replay(card_ui, message):
    async with card_ui.application() as app:
        token = await cancel_preview(app)
        app.cancel.side_effect = RecurringCancellationPending(message)
        await app.send(data=token)
        assert latest_output(app)["text"] == message
        app.cancel.assert_awaited_once()
        await app.send(data=token)
        app.cancel.assert_awaited_once()


@pytest.mark.parametrize("mapper", [cancellation_handlers._cancellation_error_message,
                                    subscription_handlers._sub_creation_error_message])
@pytest.mark.parametrize("wrapped", [False, True])
def test_database_failure_messages_and_logs_never_include_journal_payload(mapper, wrapped, caplog):
    secret = "PRIVATE_JOURNAL_CLIENT_PAYLOAD"
    sql_error = OperationalError("INSERT INTO pending_recurring_operations VALUES (:payload)",
                                 {"payload": secret}, RuntimeError(secret))
    try:
        if wrapped:
            raise DatabaseOperationError("Database unavailable") from sql_error
        raise sql_error
    except (DatabaseOperationError, OperationalError) as error:
        message = mapper(error, 123)
    assert secret not in message and secret not in caplog.text
    assert "INSERT INTO" not in caplog.text and "Traceback" not in caplog.text
    assert "OperationalError" in caplog.text or "DatabaseOperationError" in caplog.text
    assert message and "✅" not in message


@pytest.mark.asyncio
async def test_admin_database_error_preserves_private_journal_and_does_not_replay(card_ui, caplog):
    secret = "PRIVATE_JOURNAL_CLIENT_PAYLOAD"
    async with card_ui.application() as app:
        token = await cancel_preview(app)
        app.cancel.side_effect = OperationalError("INSERT INTO journal VALUES (:payload)",
                                                  {"payload": secret}, RuntimeError(secret))
        await app.send(data=token)
        assert "Не удалось завершить проверку" in latest_output(app)["text"]
        assert secret not in str(latest_output(app)) and secret not in caplog.text
        await app.send(data=token)
        app.cancel.assert_awaited_once()
