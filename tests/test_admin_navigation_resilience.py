"""One-use UI transitions survive transport failures, not cancellation or bugs."""

import asyncio
import datetime as dt
import inspect
from pathlib import Path
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import BadRequest, TimedOut

from appointment_bot import texts
from appointment_bot.config import settings
from appointment_bot.handlers import (
    admin_clients_handlers as clients, admin_panel_handlers as panel,
    admin_week_handlers as week, appointment_handlers as appointments,
    cancellation_handlers as cancellation, constants as c,
    start_handlers as start, subscription_handlers as subscription,
)
from appointment_bot.handlers.states import State


def scene():
    admin_id = settings.ADMIN_IDS[0]
    message = NS(message_id=42, reply_text=AsyncMock())
    query = NS(message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
               edit_message_reply_markup=AsyncMock())
    update = NS(callback_query=query, effective_message=message, message=None,
                effective_user=NS(id=admin_id), effective_chat=NS(id=admin_id, type="private"))
    context = NS(user_data={}, bot_data={}, bot=NS(send_message=AsyncMock()),
                 application=NS(user_data={}, drop_user_data=Mock(), stop_running=Mock()))
    return update, context


@pytest.fixture
def navigation(request, monkeypatch):
    update, context = scene()
    query = update.callback_query
    token, continuation = "a" * 8, AsyncMock(return_value=State.CHOOSING)
    monkeypatch.setattr(start, "recover_expired_action", AsyncMock(return_value=State.CHOOSING))
    if request.param == "appointments":
        key = c.UD_APPOINTMENTS_MENU_TOKEN
        query.data = f"my_appointments:cancel:{token}"
        handler = appointments.handle_my_appointments_action
        monkeypatch.setattr(appointments, "initiate_cancel_flow", continuation)
    elif request.param == "frequency":
        key = c.UD_SUBSCRIPTION_FREQUENCY_TOKEN
        query.data = f"sub_frequency:weekly:{token}"
        handler = subscription.handle_sub_frequency_selection
        monkeypatch.setattr(subscription, "_refresh_sub_dates", continuation)
    elif request.param == "cancel_reason":
        key = c.UD_CANCEL_REASON_TOKEN
        query.data = f"cancel_reason:{next(iter(texts.CANCELLATION_REASON_OPTIONS))}:{token}"
        context.user_data.update({c.UD_CANCEL_REASON_DRAFT: {"scope": "single"},
                                 c.UD_CANCEL_PREVIEW: {"event_id": "synthetic", "etag": "v1", "details": "meeting"}})
        monkeypatch.setattr(cancellation, "_show_cancellation_confirmation", continuation)

        async def handler(update, context):
            return await cancellation._handle_cancel_reason(update, context, query.data.split(":"))
    elif request.param == "cancel_preview":
        key = c.UD_APPOINTMENT_CANCEL_TOKEN
        query.data = f"select_cancel:{token}:selection"
        context.user_data[c.UD_CANCELLATION_DETAILS] = {"selection": {"event_id": "synthetic", "details": "meeting"}}
        monkeypatch.setattr(cancellation, "show_cancel_preview_for_selection", continuation)

        async def handler(update, context):
            return await cancellation._show_cancel_preview(update, context, "selection", query.data.split(":")[1])
    else:
        assert request.param == "week"
        key, token = week.UD_ADMIN_WEEK, "a" * 16
        query.data = f"admin_week:current:{token}"
        context.user_data[key] = {"token": token, "expires": time.monotonic() + 60,
                                  "admin_id": update.effective_user.id, "message_id": 42,
                                  "actions": {"current": None}, "week_start": dt.date(2030, 10, 7).isoformat()}
        monkeypatch.setattr(week, "_render", continuation)
        handler = week.week_callback
    if request.param != "week":
        context.user_data[key] = token
    return NS(update=update, context=context, handler=handler, query=query,
              key=key, continuation=continuation)


NAVIGATION = ["appointments", "frequency", "cancel_reason", "cancel_preview", "week"]


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation", NAVIGATION, indirect=True)
@pytest.mark.parametrize("failure", [BadRequest, TimedOut])
async def test_navigation_ack_failure_does_not_lose_action_or_allow_replay(navigation, failure):
    case = navigation

    async def failed_ack(*args, **kwargs):
        assert case.key not in case.context.user_data
        raise failure("synthetic transport failure")

    case.query.answer.side_effect = failed_ack
    await case.handler(case.update, case.context)
    case.continuation.assert_awaited_once()
    case.query.answer.side_effect = None
    await case.handler(case.update, case.context)
    case.continuation.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation", NAVIGATION, indirect=True)
@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
async def test_navigation_preserves_task_cancellation_and_programming_errors(navigation, failure):
    case = navigation
    case.query.answer.side_effect = failure("synthetic interruption")
    with pytest.raises(failure):
        await case.handler(case.update, case.context)
    assert case.key not in case.context.user_data
    case.continuation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation", NAVIGATION, indirect=True)
async def test_bad_navigation_token_never_performs_transition(navigation):
    case = navigation
    case.query.data = case.query.data.replace("aaaaaaaa", "bbbbbbbb")
    await case.handler(case.update, case.context)
    case.continuation.assert_not_awaited()


@pytest.fixture
def destructive(request, monkeypatch):
    update, context = scene()
    token = "a" * 16
    if request.param == "stop":
        monkeypatch.setattr(settings, "ALLOW_REMOTE_TERMINATE", True)
        key = c.UD_ADMIN_ACTION
        context.user_data[key] = {"token": token, "expires": time.monotonic() + 60, "action": "stop"}
        update.callback_query.data = f"admin_action:confirm:{token}"
        handler, operation = panel.confirm_action, context.application.stop_running
    else:
        assert request.param in ("delete_one", "purge")
        key = c.UD_ADMIN_CLIENT_DELETE
        snapshot = NS(target_chat_id=2002 if request.param == "delete_one" else None)
        context.user_data[key] = {"token": token, "expires": time.monotonic() + 60,
                                  "snapshot": snapshot, "ready": True, "page": 0}
        update.callback_query.data = f"admin_clients:confirm:{token}"
        operation = AsyncMock(return_value=NS(chat_ids=[2002], backup_path=Path("synthetic-backup.sqlite3")))
        context.bot_data["scheduler_service"] = NS(delete_client_profiles=operation)
        monkeypatch.setattr(clients, "_load_page", Mock(return_value=("remaining", None)))

        async def handler(update, context):
            return await inspect.unwrap(clients.list_clients)(update, context, db=Mock())
    return NS(update=update, context=context, handler=handler, operation=operation, key=key)


@pytest.mark.asyncio
@pytest.mark.parametrize("destructive", ["delete_one", "purge", "stop"], indirect=True)
@pytest.mark.parametrize("failure", [BadRequest, TimedOut])
async def test_progress_error_does_not_lose_confirmed_operation(destructive, failure):
    case = destructive

    async def failed_progress(*args, **kwargs):
        assert case.key not in case.context.user_data
        if args[0].startswith(("Создаю резервную копию", "Команда принята.")):
            raise failure("synthetic transport failure")

    case.update.callback_query.edit_message_text.side_effect = failed_progress
    await case.handler(case.update, case.context)
    case.operation.assert_called_once()
    if isinstance(case.operation, AsyncMock):
        case.operation.assert_awaited_once()
    await case.handler(case.update, case.context)
    case.operation.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("destructive", ["delete_one", "purge", "stop"], indirect=True)
@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
async def test_progress_does_not_hide_cancellation_or_programmer_error(destructive, failure):
    case = destructive
    case.update.callback_query.edit_message_text.side_effect = failure("synthetic interruption")
    with pytest.raises(failure):
        await case.handler(case.update, case.context)
    case.operation.assert_not_called()
    assert case.key not in case.context.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize("destructive", ["delete_one", "purge"], indirect=True)
async def test_missing_backup_still_rejects_deletion_after_progress_failure(destructive):
    case = destructive
    case.update.callback_query.edit_message_text.side_effect = [TimedOut(), None]
    case.operation.side_effect = clients.BackupError("synthetic backup failure")
    await case.handler(case.update, case.context)
    case.operation.assert_awaited_once()
    case.context.application.drop_user_data.assert_not_called()
    assert "Данные не удалены" in case.update.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("destructive", ["stop"], indirect=True)
async def test_stop_still_rechecks_explicit_configuration(destructive, monkeypatch):
    case = destructive
    monkeypatch.setattr(settings, "ALLOW_REMOTE_TERMINATE", False)
    monkeypatch.setattr(panel, "open_menu", AsyncMock())
    await case.handler(case.update, case.context)
    case.operation.assert_not_called()
    assert "остановка отключена" in case.update.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [BadRequest, TimedOut])
async def test_week_back_retires_buttons_best_effort(monkeypatch, failure):
    update, context = scene()
    token = "a" * 16
    update.callback_query.data = f"admin_week:back:{token}"
    context.user_data[week.UD_ADMIN_WEEK] = {
        "token": token, "expires": time.monotonic() + 60, "admin_id": update.effective_user.id,
        "message_id": 42, "actions": {"back": None}, "week_start": "2030-10-07",
    }
    update.callback_query.edit_message_reply_markup.side_effect = failure("synthetic")
    opened = AsyncMock()
    monkeypatch.setattr(panel, "open_menu", opened)
    await week.week_callback(update, context)
    opened.assert_awaited_once_with(update, context, "schedule")
