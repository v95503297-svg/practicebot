"""Edits never act as new messages, before any stateful or standalone handler."""

from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from appointment_bot import main, texts
from appointment_bot.handlers import admin_panel_handlers as panel, constants as c, start_handlers
from appointment_bot.handlers.states import State
from test_menu_scenarios import BOT_USER, OfflineTelegramRequest

ADMIN = 1001


@pytest.fixture
def guarded_dialog(booking_scenario, monkeypatch):
    reads = Mock(wraps=booking_scenario.db.get_session)
    monkeypatch.setattr(booking_scenario.db, "get_session", reads)

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        main.register_update_guards(app, booking_scenario.db)
        conversation = main.build_conversation_handler()
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))
        app.add_handler(CommandHandler("ping", start_handlers.ping_handler))
        app.add_handler(CommandHandler("my_id", start_handlers.get_my_id))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                       start_handlers.recover_conversation_after_restart))

        async def on_error(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(on_error)
        async with app:
            reads.reset_mock()
            yield SimpleNamespace(app=app, conversation=conversation, request=request, reads=reads, errors=errors)
        assert errors == []
        assert request.unexpected == []

    return application


def message_update(bot, text, kind="message"):
    channel = kind == "edited_channel_post"
    message = {"message_id": 123, "date": 1,
               "chat": {"id": -2002 if channel else ADMIN, "type": "channel" if channel else "private"},
               "from": {"id": ADMIN, "is_bot": False, "first_name": "Synthetic admin"}, "text": text}
    if kind.startswith("edited_"):
        message["edit_date"] = 2
    if text.startswith("/"):
        message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
    return Update.de_json({"update_id": 123, kind: message}, bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["edited_message", "edited_channel_post", "edited_business_message"])
@pytest.mark.parametrize("state, text", [
    (None, panel.CLIENTS),
    (State.ADMIN_BOOKING, panel.CLIENTS),
    (State.ADMIN_BOOKING, texts.CONTACT_DETAILS_TEXT),
    (State.CANCELLATION_REASON, texts.BOOK_SESSION_TEXT),
    (State.ADMIN_VIEW_DATE, "09.10.2030"),
    (State.ADMIN_CLIENT_SEARCH, panel.CLIENTS),
    (State.FEEDBACK_CONFIRM, "/start"),
    (None, "/ping"),
    (None, "/my_id"),
    (None, "previous message"),
])
async def test_edits_do_not_read_services_change_state_or_send_replies(guarded_dialog, kind, state, text):
    async with guarded_dialog() as scene:
        scene.app.user_data[ADMIN].update({c.UD_NAME: "Synthetic admin",
                                           c.UD_ADMIN_BOOKING: {"token": "a" * 16, "stage": "confirm"},
                                           c.UD_ADMIN_SECTION: "clients"})
        if state is not None:
            scene.conversation._conversations[(ADMIN, ADMIN)] = state
        before_data = deepcopy(dict(scene.app.user_data))
        before_states = deepcopy(scene.conversation._conversations)
        before_calls = len(scene.request.calls)
        await scene.app.process_update(message_update(scene.app.bot, text, kind))
        assert scene.errors == []
        assert dict(scene.app.user_data) == before_data
        assert scene.conversation._conversations == before_states
        assert len(scene.request.calls) == before_calls
        scene.reads.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text, expected", [("/ping", "Pong!"), ("/my_id", "1001"), ("/admin", "Админские команды")])
async def test_new_text_commands_still_reach_their_handlers(guarded_dialog, text, expected):
    async with guarded_dialog() as scene:
        await scene.app.process_update(message_update(scene.app.bot, text))
        assert scene.errors == []
        assert any(expected in call["parameters"].get("text", "") for call in scene.request.calls)


@pytest.mark.asyncio
async def test_real_callback_navigation_is_not_blocked(guarded_dialog):
    async with guarded_dialog() as scene:
        update = Update.de_json({"update_id": 124, "callback_query": {
            "id": "synthetic", "chat_instance": "offline", "data": "admin_panel:clients",
            "from": {"id": ADMIN, "is_bot": False, "first_name": "Synthetic admin"},
            "message": {"message_id": 123, "date": 1, "from": BOT_USER,
                        "chat": {"id": ADMIN, "type": "private"}},
        }}, scene.app.bot)
        await scene.app.process_update(update)
        assert scene.errors == []
        assert scene.conversation._conversations[(ADMIN, ADMIN)] is State.ADMIN_PANEL
        assert scene.app.user_data[ADMIN][c.UD_ADMIN_SECTION] == "clients"
