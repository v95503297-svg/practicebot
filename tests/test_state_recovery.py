"""Восстановление интерфейса после потери состояния при перезапуске."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import warnings

import pytest
from telegram import Chat, InaccessibleMessage
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler
from telegram.warnings import PTBUserWarning

from appointment_bot import texts
from appointment_bot.main import _mixed_update_conversation_handler
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.start_handlers import (
    recover_conversation_after_restart,
    recover_stale_callback_after_restart,
    recover_expired_action,
    start_choice,
)
from appointment_bot.handlers.states import State


def _message_update(text: str):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=123, type="private"),
        effective_user=SimpleNamespace(id=123),
        message=message,
        callback_query=None,
    )
    return update, message


@pytest.mark.asyncio
async def test_main_menu_button_recovers_without_start_command():
    update, message = _message_update(texts.MANAGE_APPOINTMENTS_TEXT)
    context = SimpleNamespace(
        user_data={
            c.UD_NAME: "Анна",
            c.UD_SUBSCRIPTION_DATE: "2030-01-02",
            c.UD_WAITLIST_DRAFT: {"phase": "confirm", "token": "obsolete"},
        },
    )

    state = await start_choice(update, context)

    assert state is State.CHOOSING
    assert c.UD_SUBSCRIPTION_DATE not in context.user_data
    assert c.UD_WAITLIST_DRAFT not in context.user_data
    assert context.user_data[c.UD_NAME] == "Анна"
    message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_stale_text_restores_main_menu():
    update, message = _message_update(texts.BOOK_SESSION_TEXT)
    context = SimpleNamespace(
        user_data={
            c.UD_NAME: "Анна",
            c.UD_SELECTED_DATE: "2030-01-02",
        },
    )

    state = await recover_conversation_after_restart(update, context)

    assert state is State.CHOOSING
    assert c.UD_SELECTED_DATE not in context.user_data
    message.reply_text.assert_awaited_once()
    assert message.reply_text.await_args.args[0] == texts.MSG_MENU_RESTORED_AFTER_RESTART


@pytest.mark.asyncio
async def test_stale_inline_button_is_closed_and_main_menu_is_sent():
    query = SimpleNamespace(
        message=SimpleNamespace(is_accessible=True),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=123),
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    context = SimpleNamespace(
        user_data={c.UD_SUBSCRIPTION_DATE: "2030-01-02"},
        bot=bot,
    )

    state = await recover_stale_callback_after_restart(update, context)

    assert state is State.CHOOSING
    query.answer.assert_awaited_once()
    query.edit_message_text.assert_awaited_once_with(
        texts.MSG_MENU_RESTORED_AFTER_RESTART
    )
    bot.send_message.assert_awaited_once()
    assert c.UD_SUBSCRIPTION_DATE not in context.user_data


@pytest.mark.asyncio
async def test_mixed_conversation_suppresses_only_expected_ptb_warning():
    async def callback(_update, _context):
        return State.CHOOSING

    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        handler = _mixed_update_conversation_handler(
            entry_points=[CallbackQueryHandler(callback)],
            states={},
            fallbacks=[],
            per_user=True,
            per_chat=True,
        )

    assert handler.per_message is False
    assert not [warning for warning in captured if warning.category is PTBUserWarning]


@pytest.mark.asyncio
async def test_too_old_callback_still_restores_menu():
    query = SimpleNamespace(
        message=SimpleNamespace(is_accessible=True),
        answer=AsyncMock(side_effect=TelegramError("Query is too old")),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=123),
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    context = SimpleNamespace(user_data={}, bot=bot)

    state = await recover_stale_callback_after_restart(update, context)

    assert state is State.CHOOSING
    query.edit_message_text.assert_awaited_once()
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [recover_stale_callback_after_restart, recover_expired_action])
@pytest.mark.parametrize("failure", ["inaccessible", "deleted", "missing"])
async def test_callback_recovery_survives_uneditable_message(handler, failure):
    message = (InaccessibleMessage(chat=Chat(id=123, type="private"), message_id=1000)
               if failure == "inaccessible" else None if failure == "missing"
               else SimpleNamespace(is_accessible=True))
    query = SimpleNamespace(message=message, inline_message_id=None, answer=AsyncMock(),
                            edit_message_text=AsyncMock(side_effect=TelegramError("Message is deleted")))
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=123))
    context = SimpleNamespace(user_data={c.UD_NAME: "Synthetic",
                                         c.UD_SUBSCRIPTION_FREQUENCY_TOKEN: "old-token",
                                         c.UD_SUBSCRIPTION_RETURN_TO: "settings"},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    async def acknowledged(*args, **kwargs):
        assert context.user_data == {c.UD_NAME: "Synthetic"}
    query.answer.side_effect = acknowledged
    assert await handler(update, context) is State.CHOOSING
    assert context.user_data == {c.UD_NAME: "Synthetic"}
    context.bot.send_message.assert_awaited_once()
    if failure == "deleted":
        query.edit_message_text.assert_awaited_once()
    else:
        query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [recover_stale_callback_after_restart, recover_expired_action])
async def test_callback_recovery_does_not_hide_unexpected_type_error(handler):
    query = SimpleNamespace(message=SimpleNamespace(is_accessible=True), answer=AsyncMock(),
                            edit_message_text=AsyncMock(side_effect=TypeError("unexpected bug")))
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=123))
    context = SimpleNamespace(user_data={c.UD_SUBSCRIPTION_FREQUENCY_TOKEN: "old-token"},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    with pytest.raises(TypeError, match="unexpected bug"):
        await handler(update, context)
    assert not context.user_data
    context.bot.send_message.assert_not_awaited()
