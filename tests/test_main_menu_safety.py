"""Real private/group routes and fault boundaries; never external APIs or live data."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import BadRequest, TimedOut
from telegram.ext import ApplicationHandlerStop

from appointment_bot import texts
from appointment_bot.broadcast_service import BroadcastService
from appointment_bot.config import settings
from appointment_bot.database_models import Client
from appointment_bot.handlers import (
    admin_handlers, admin_panel_handlers as panel, booking_handlers as booking,
    common_utils, constants as c, profile_registration_handlers as registration,
    start_handlers as start, subscription_handlers as subscription,
)
from appointment_bot.handlers.states import State
from appointment_bot.repositories import ClientRepository, DatabaseOperationError
from test_menu_scenarios import CLIENT_ID, menu_scene  # noqa: F401


def input_update(text="", *, user_id=101, chat_id=None, chat_type="private", callback=None):
    chat = NS(id=user_id if chat_id is None else chat_id, type=chat_type)
    message = NS(text=text, chat=chat, from_user=NS(username="synthetic_username"), reply_text=AsyncMock())
    query = None if callback is None else NS(
        data=callback, message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    return NS(effective_user=NS(id=user_id), effective_chat=chat, effective_message=message,
              message=message if query is None else None, callback_query=query)


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type,chat_id", [("group", -777), ("supergroup", -100777), ("private", 9999)])
@pytest.mark.parametrize("callback", [False, True])
async def test_private_profile_group_input_preserves_private_dialog(menu_scene, chat_type, chat_id, callback):
    async with menu_scene.application() as app:
        await app.send(texts.PROFILE_MENU_TEXT)
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        await app.send(texts.EDIT_NAME_TEXT)
        assert app.state is State.NAME
        before = deepcopy(app.app.user_data[CLIENT_ID])
        start_index = len(app.request.calls)
        await app.send(
            "Не сохранять это имя", data="appointment:open:" + "a" * 24 if callback else None,
            chat_id=chat_id, chat_type=chat_type,
        )
        assert app.state is State.NAME
        assert app.app.user_data[CLIENT_ID] == before
        assert (chat_id, CLIENT_ID) not in app.conversation._conversations
        for call in app.request.calls[start_index:]:
            output = call["parameters"].get("text", "")
            assert before[c.UD_NAME] not in output
            assert before[c.UD_TELEGRAM_CONTACT] not in output
        assert menu_scene.database_state() == menu_scene.before
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.CLIENT_DATA
        assert app.app.user_data[CLIENT_ID][c.UD_NAME] == before[c.UD_NAME]


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [registration.handle_name, registration.handle_tg_username_input])
async def test_direct_registration_rejects_group_before_state_or_storage(handler):
    update = input_update("Synthetic name", chat_id=-777, chat_type="group")
    context = NS(user_data={c.UD_NAME: "Private name", c.UD_TELEGRAM_CONTACT: "Private contact"})
    db = Mock()
    before = deepcopy(context.user_data)
    assert await handler(update, context, db=db) is None
    assert context.user_data == before
    db.get_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [BadRequest, TimedOut, RuntimeError, asyncio.CancelledError])
async def test_group_guard_remains_closed_if_denial_cannot_be_delivered(failure):
    update = input_update(chat_id=-777, chat_type="group", callback="anything")
    update.callback_query.answer.side_effect = failure("synthetic failure")
    guard = common_utils.build_private_chat_guard()
    with pytest.raises(asyncio.CancelledError if failure is asyncio.CancelledError else ApplicationHandlerStop):
        await guard.callback(update, NS())


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_failed_name_commit_does_not_publish_name_or_contact(booking_scenario, monkeypatch, registered):
    db = booking_scenario.db
    chat_id = 101 if registered else 90909
    with db.get_session() as session:
        client = session.get(Client, chat_id)
        before = {c.UD_NAME: client.name, c.UD_TELEGRAM_CONTACT: client.telegram_contact} if client else {}
    context = NS(user_data=deepcopy(before), bot_data={"di_container": NS(db=lambda: db)})
    update = input_update("Synthetic new name", user_id=chat_id)
    monkeypatch.setattr(ClientRepository, "save", Mock(side_effect=DatabaseOperationError("synthetic failure")))
    with pytest.raises(DatabaseOperationError):
        await registration.handle_name(update, context, db=db)
    assert context.user_data == before
    await start.start_bot(update, context)
    assert "Synthetic new name" not in update.message.reply_text.await_args.args[0]
    with db.get_session() as session:
        client = session.get(Client, chat_id)
        assert (client is not None) is registered
        if client:
            assert client.name == before[c.UD_NAME]
            assert client.telegram_contact == before[c.UD_TELEGRAM_CONTACT]


@pytest.mark.asyncio
async def test_failed_contact_commit_preserves_cache_and_database(booking_scenario, monkeypatch):
    db = booking_scenario.db
    with db.get_session() as session:
        client = session.get(Client, 101)
        before = {c.UD_NAME: client.name, c.UD_TELEGRAM_CONTACT: client.telegram_contact}
    context = NS(user_data=deepcopy(before), bot_data={"di_container": NS(db=lambda: db)})
    monkeypatch.setattr(ClientRepository, "save", Mock(side_effect=DatabaseOperationError("synthetic failure")))
    with pytest.raises(DatabaseOperationError):
        await registration.handle_tg_username_input(input_update("@synthetic_contact"), context, db=db)
    assert context.user_data == before
    with db.get_session() as session:
        assert session.get(Client, 101).telegram_contact == before[c.UD_TELEGRAM_CONTACT]


@pytest.mark.asyncio
async def test_contact_edit_after_profile_removal_requires_registration(booking_scenario):
    db = booking_scenario.db
    context = NS(user_data={c.UD_NAME: "Stale name", c.UD_TELEGRAM_CONTACT: "Stale contact"},
                 bot_data={"di_container": NS(db=lambda: db)})
    update = input_update("@synthetic_contact", user_id=90909)
    assert await registration.handle_tg_username_input(update, context, db=db) is State.NAME
    assert c.UD_NAME not in context.user_data and c.UD_TELEGRAM_CONTACT not in context.user_data
    with db.get_session() as session:
        assert session.get(Client, 90909) is None
    assert texts.MSG_TG_CONTACT_UPDATED not in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [BadRequest, TimedOut, asyncio.CancelledError])
async def test_broadcast_runs_once_after_persistence_even_if_progress_fails(booking_scenario, failure, mocker):
    service = BroadcastService(booking_scenario.db, delay_seconds=0)
    create = mocker.spy(service, "create")
    run = mocker.spy(service, "run")
    tasks = []

    def create_task(coroutine, **_kwargs):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    update = input_update("да", user_id=settings.ADMIN_IDS[0])
    update.message.reply_text.side_effect = failure("synthetic progress failure")
    context = NS(user_data={"broadcast_message": "Synthetic mailing"},
                 application=NS(create_task=create_task), bot=NS(send_message=AsyncMock()))
    try:
        if failure is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await admin_handlers.confirm_and_send_broadcast(update, context, broadcast_service=service)
        else:
            await admin_handlers.confirm_and_send_broadcast(update, context, broadcast_service=service)
    finally:
        await asyncio.gather(*tasks)
    create.assert_called_once()
    run.assert_awaited_once()
    result = service.get_progress()
    assert result.pending_count == 0 and result.sent_count == result.total_count
    assert result.total_count > 0
    update.message.reply_text.side_effect = None
    await admin_handlers.confirm_and_send_broadcast(update, context, broadcast_service=service)
    create.assert_called_once()
    run.assert_awaited_once()


@pytest.fixture
def read_navigation(request, monkeypatch):
    update = input_update(user_id=settings.ADMIN_IDS[0], callback="")
    context = NS(user_data={}, bot_data={}, bot=NS(send_message=AsyncMock()))
    continuation = AsyncMock(return_value=State.CHOOSING)
    if request.param in ("booking_date", "booking_time"):
        update.callback_query.data = "select_date:2030-10-01" if request.param == "booking_date" else "booking_back_dates"
        handler = booking.handle_date_callback if request.param == "booking_date" else booking.handle_time_callback
        monkeypatch.setattr(booking, "_return_to_booking_dates", continuation)
    elif request.param == "subscription_date":
        update.callback_query.data = "sub_date_back"
        handler = subscription.handle_sub_date_selection
        monkeypatch.setattr(subscription, "_prompt_sub_frequency", continuation)
    else:
        update.callback_query.data = "admin_panel:clients"
        handler = panel.panel_callback
        monkeypatch.setattr(panel, "open_menu", continuation)
    return update, context, handler, continuation


@pytest.mark.asyncio
@pytest.mark.parametrize("read_navigation", ["booking_date", "booking_time", "subscription_date", "panel"], indirect=True)
@pytest.mark.parametrize("failure", [BadRequest, TimedOut, asyncio.CancelledError, RuntimeError])
async def test_read_navigation_ack_only_suppresses_transport_errors(read_navigation, failure):
    update, context, handler, continuation = read_navigation
    update.callback_query.answer.side_effect = failure("synthetic failure")
    if failure in (BadRequest, TimedOut):
        assert await handler(update, context) is State.CHOOSING
        continuation.assert_awaited_once()
    else:
        with pytest.raises(failure):
            await handler(update, context)
        continuation.assert_not_awaited()
