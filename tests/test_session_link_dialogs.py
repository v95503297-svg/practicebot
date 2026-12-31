"""Client video-link UI through real offline routing and temporary SQLite."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy.exc import SQLAlchemyError
from telegram import Update
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import bot_keyboards, google_calendar_client, google_calendar_services, texts
from appointment_bot.access_control import UserAccessRepository
from appointment_bot.database_models import Client, PendingReschedule
from appointment_bot.handlers import constants as c, session_link_handlers as handlers, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler, register_update_guards
from test_menu_scenarios import BOT_USER, OfflineTelegramRequest


CLIENT, OTHER = 2222, 3333
URL = "https://www.remotemdr.com/ru/session/" + "a" * 24
REPLACEMENT = "https://www.remotemdr.com/ru/session/" + "b" * 24
OTHER_URL = "https://www.remotemdr.com/ru/session/" + "c" * 24


class Driver:
    def __init__(self, app, conversation, request, errors):
        self.app, self.conversation, self.request, self.errors = app, conversation, request, errors
        self.sequence = 0

    @property
    def state(self):
        return self.conversation._conversations.get((CLIENT, CLIENT))

    @property
    def output(self):
        return next(call["parameters"] for call in reversed(self.request.calls)
                    if call["method"] in {"sendMessage", "editMessageText"})

    def urls(self):
        return [button["url"] for row in self.output.get("reply_markup", {}).get("inline_keyboard", [])
                for button in row if "url" in button]

    @property
    def reply_keyboard(self):
        for call in reversed(self.request.calls):
            if call["method"] != "sendMessage":
                continue
            markup = call["parameters"].get("reply_markup", {})
            if "keyboard" in markup:
                return markup
            if markup.get("remove_keyboard"):
                return None
        return None

    async def send(self, text=None, *, data=None, user_id=CLIENT, chat_id=None, chat_type="private", edited=False):
        self.sequence += 1
        user = {"id": user_id, "is_bot": False, "first_name": "Synthetic client"}
        message = {"message_id": 1000, "date": 1, "from": user,
                   "chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type}}
        payload = {"update_id": self.sequence}
        if data is None:
            message["text"] = text
            if text.startswith("/"):
                message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
            payload["edited_message" if edited else "message"] = message
        else:
            message["from"] = BOT_USER
            payload["callback_query"] = {"id": f"session-link-{self.sequence}", "chat_instance": "offline",
                                         "from": user, "data": data, "message": message}
        await self.app.process_update(Update.de_json(payload, self.app.bot))
        assert not self.errors, self.errors
        assert not self.request.unexpected


@pytest.fixture
def link_ui(tmp_path, monkeypatch, migrated_scenario_template):
    from appointment_bot.database_models import ClientSessionLink
    from appointment_bot.session_links import ClientSessionLinkService, validate_session_url

    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "session-links.sqlite3")
    with db.get_session() as session:
        for user, url in ((CLIENT, URL), (OTHER, OTHER_URL)):
            session.add(Client(chat_id=user, name=f"Synthetic client {user}", telegram_contact="@synthetic"))
            session.add(ClientSessionLink(chat_id=user, url=url, session_key=url.rsplit("/", 1)[-1],
                                           version="1" * 32, updated_at=1, updated_by=1001))
        session.commit()
    service = ClientSessionLinkService(db)
    service.get_for_client = Mock(wraps=service.get_for_client)
    forbidden = AsyncMock(side_effect=AssertionError("Video link must not access Calendar or credentials"))
    monkeypatch.setattr(google_calendar_services, "_list_events", forbidden)
    monkeypatch.setattr(google_calendar_client, "get_valid_token", forbidden)

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=db, session_link_service=service, di_container=SimpleNamespace(db=lambda: db))
        conversation = build_conversation_handler()
        register_update_guards(app, db)
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))

        async def on_error(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(on_error)
        async with app:
            yield Driver(app, conversation, request, errors)
        assert not errors

    def replace(url, *, user=CLIENT):
        with db.get_session() as session:
            row = session.get(ClientSessionLink, user)
            row.url, row.version = url, "2" * 32
            row.session_key = validate_session_url(url)[1] if url else None
            session.commit()

    try:
        yield SimpleNamespace(application=application, service=service, db=db, replace=replace, forbidden=forbidden)
        forbidden.assert_not_awaited()
    finally:
        db.engine.dispose()


@pytest.mark.asyncio
async def test_zoom_link_opens_from_client_menu_with_passcode_and_protection(link_ui):
    url = "https://us02web.zoom.us/j/12345678901?pwd=Synthetic.Test_1"
    link_ui.replace(url)
    async with link_ui.application() as app:
        await app.send(texts.SESSION_LINK_TEXT)
        assert app.urls() == [url]
        assert app.output["protect_content"] is True
        assert app.output["link_preview_options"]["is_disabled"] is True
        assert "постоянная" not in app.output["text"]
        assert url not in app.output["text"]
        assert url not in repr(dict(app.app.user_data))


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True])
async def test_cold_entry_shows_own_link_without_bookings_and_never_caches_url(link_ui, callback):
    async with link_ui.application() as app:
        await app.send(None if callback else texts.SESSION_LINK_TEXT,
                       data="session_link:open" if callback else None)
        assert app.urls() == [URL]
        assert app.output["protect_content"] is True
        assert app.output["link_preview_options"]["is_disabled"] is True
        assert app.output.get("parse_mode") is None
        assert URL not in app.output["text"]
        assert URL not in repr(dict(app.app.user_data))
        link_ui.service.get_for_client.assert_called_once_with(CLIENT)
        assert app.state is State.EDIT_INFO_MENU


@pytest.mark.asyncio
async def test_old_button_always_reads_updated_or_removed_link_after_restart(link_ui):
    async with link_ui.application() as app:
        await app.send(data="session_link:open")
        assert app.urls() == [URL]
        link_ui.replace(REPLACEMENT)
        await app.send(data="session_link:open")
        assert app.urls() == [REPLACEMENT]
    async with link_ui.application() as restarted:
        await restarted.send(data="session_link:open")
        assert restarted.urls() == [REPLACEMENT]
        link_ui.replace(None)
        await restarted.send(data="session_link:open")
        assert not restarted.urls()
        assert "Ссылки пока нет" in restarted.output["text"]
    assert link_ui.service.get_for_client.call_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"chat_id": -123, "chat_type": "group"}, {"chat_id": OTHER}])
@pytest.mark.parametrize("callback", [False, True])
async def test_private_identity_guard_precedes_link_read(link_ui, identity, callback):
    async with link_ui.application() as app:
        await app.send(None if callback else texts.SESSION_LINK_TEXT,
                       data="session_link:open" if callback else None, **identity)
        link_ui.service.get_for_client.assert_not_called()
        assert URL not in repr(app.request.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["blocked", "deleted", "unknown"])
async def test_client_without_current_profile_or_access_never_receives_url(link_ui, reason):
    with link_ui.db.get_session() as session:
        if reason == "blocked":
            UserAccessRepository(session).set_blocked(CLIENT, True, expected=False, actor=1001)
        elif reason == "deleted":
            session.delete(session.get(Client, CLIENT))
            session.commit()
    async with link_ui.application() as app:
        await app.send(data="session_link:open", user_id=9999 if reason == "unknown" else CLIENT)
        assert URL not in repr(app.request.calls)
        assert OTHER_URL not in repr(app.request.calls)


@pytest.mark.asyncio
async def test_callback_never_accepts_a_different_client_identifier(link_ui):
    async with link_ui.application() as app:
        await app.send(data=f"session_link:open:{OTHER}")
        link_ui.service.get_for_client.assert_not_called()
        await app.send(data="session_link:open", user_id=OTHER)
        assert app.urls() == [OTHER_URL]
        assert URL not in repr(app.request.calls)


@pytest.mark.asyncio
async def test_missing_link_has_existing_contact_navigation_and_current_main_menu(link_ui):
    link_ui.replace(None)
    async with link_ui.application() as app:
        await app.send(texts.SESSION_LINK_TEXT)
        assert not app.urls()
        await app.send(data="session_link:contact")
        assert app.state is State.CONTACT_MENU
        assert texts.FEEDBACK_TEXT in repr(app.output["reply_markup"])
        await app.send(data="session_link:menu")
        assert app.state is State.CHOOSING
        assert app.output["reply_markup"] == bot_keyboards.main_menu_keyboard(CLIENT).to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", [State.DATE, State.SETTING_REMINDER, State.FEEDBACK_INPUT,
                                      State.CONFIRMING_BOOKING, State.VIEWING_APPOINTMENTS])
async def test_video_menu_is_restart_safe_from_other_dialogs_and_preserves_profile(link_ui, previous):
    async with link_ui.application() as app:
        app.conversation._conversations[(CLIENT, CLIENT)] = previous
        profile = {c.UD_NAME: "Cached name", c.UD_TELEGRAM_CONTACT: "@cached"}
        app.app.user_data[CLIENT].update(profile | {c.UD_BOOKING_CONFIRM_TOKEN: "old-token"})
        await app.send(texts.SESSION_LINK_TEXT)
        assert app.urls() == [URL]
        assert app.state is State.EDIT_INFO_MENU
        assert dict(app.app.user_data[CLIENT]) == profile


@pytest.mark.asyncio
async def test_pending_reschedule_does_not_block_read_only_video_link(link_ui):
    with link_ui.db.get_session() as session:
        session.add(PendingReschedule(chat_id=CLIENT, payload="{}"))
        session.commit()
    async with link_ui.application() as app:
        await app.send(data="session_link:open")
        assert app.urls() == [URL]
    with link_ui.db.get_session() as session:
        assert session.get(PendingReschedule, CLIENT).payload == "{}"


@pytest.mark.asyncio
async def test_edited_menu_message_does_not_read_or_send_link(link_ui):
    async with link_ui.application() as app:
        await app.send(texts.SESSION_LINK_TEXT, edited=True)
        link_ui.service.get_for_client.assert_not_called()
        assert not any(call["method"] == "sendMessage" for call in app.request.calls)


@pytest.mark.asyncio
async def test_database_error_does_not_leak_link_in_logs_or_response(link_ui, caplog):
    link_ui.service.get_for_client.side_effect = SQLAlchemyError("private-url=" + URL)
    async with link_ui.application() as app:
        await app.send(texts.SESSION_LINK_TEXT)
        assert not app.urls()
        assert "Не удалось" in app.output["text"]
        assert URL not in caplog.text and URL not in repr(app.request.calls)


@pytest.mark.asyncio
async def test_telegram_error_redacts_private_link_instead_of_reaching_shared_error_logger(caplog):
    message = SimpleNamespace(reply_text=AsyncMock(side_effect=[None, BadRequest("private-url=" + URL), None]))
    update = SimpleNamespace(effective_user=SimpleNamespace(id=CLIENT),
                             effective_chat=SimpleNamespace(id=CLIENT, type="private"),
                             effective_message=message, message=message, callback_query=None)
    context = SimpleNamespace(user_data={}, bot_data={"session_link_service": SimpleNamespace(
        get_for_client=Mock(return_value=URL),
    )})
    assert await handlers.show_session_link(update, context) is State.EDIT_INFO_MENU
    assert message.reply_text.await_count == 3
    calls = message.reply_text.await_args_list
    assert calls[0].kwargs["reply_markup"].to_dict() == {"remove_keyboard": True}
    assert calls[1].kwargs["reply_markup"].inline_keyboard[0][0].url == URL
    assert "session_link:settings" in repr(calls[2].kwargs["reply_markup"])
    assert URL not in caplog.text
    assert URL not in repr(message.reply_text.await_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("previous,keyboard", [
    (State.EDIT_INFO_MENU, bot_keyboards.info_menu_keyboard()),
    (State.BOOKING_MENU, bot_keyboards.booking_menu_keyboard()),
    (State.MANAGE_SUBSCRIPTION, bot_keyboards.subscription_management_keyboard(True)),
])
@pytest.mark.parametrize("callback", [False, True])
async def test_video_retires_old_lower_keyboard_and_inline_back_restores_profile(link_ui, previous, keyboard, callback):
    async with link_ui.application() as app:
        app.conversation._conversations[(CLIENT, CLIENT)] = previous
        await app.app.bot.send_message(CLIENT, "Предыдущее меню", reply_markup=keyboard)
        assert app.reply_keyboard == keyboard.to_dict()

        await app.send(None if callback else texts.SESSION_LINK_TEXT,
                       data="session_link:open" if callback else None)
        assert app.urls() == [URL]
        assert app.reply_keyboard is None
        assert app.state is State.EDIT_INFO_MENU

        await app.send(data="session_link:settings")
        assert app.reply_keyboard == bot_keyboards.info_menu_keyboard().to_dict()
        assert app.state is State.EDIT_INFO_MENU
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.reply_keyboard == bot_keyboards.profile_menu_keyboard().to_dict()
        assert app.state is State.PROFILE_MENU
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.reply_keyboard == bot_keyboards.main_menu_keyboard(CLIENT).to_dict()
        assert app.state is State.CHOOSING


@pytest.mark.parametrize("reminder", [False, True])
def test_card_and_reminder_contain_only_generic_video_callback(reminder):
    keyboard = bot_keyboards.appointment_card_keyboard("a" * 24, reminder=reminder)
    video = [button for row in keyboard.inline_keyboard for button in row
             if button.text == texts.SESSION_LINK_TEXT]
    assert len(video) == 1 and video[0].callback_data == "session_link:open"
    assert all(button.url is None for row in keyboard.inline_keyboard for button in row)
    assert texts.SESSION_LINK_TEXT not in {button.text for row in bot_keyboards.main_menu_keyboard(CLIENT).keyboard
                                          for button in row}
    assert texts.SESSION_LINK_TEXT in {button.text for row in bot_keyboards.info_menu_keyboard().keyboard
                                          for button in row}


@pytest.mark.asyncio
async def test_profile_video_profile_roundtrip_and_visible_reply_actions_work(link_ui):
    async with link_ui.application() as app:
        await app.send(texts.PROFILE_MENU_TEXT)
        assert app.state is State.PROFILE_MENU
        assert app.output['reply_markup'] == bot_keyboards.profile_menu_keyboard().to_dict()
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        assert app.output['reply_markup'] == bot_keyboards.info_menu_keyboard().to_dict()
        await app.send(texts.SESSION_LINK_TEXT)
        assert app.urls() == [URL]
        assert app.reply_keyboard is None
        assert app.state is State.EDIT_INFO_MENU
        assert 'session_link:settings' in repr(app.output['reply_markup'])
        assert 'session_link:menu' not in repr(app.output['reply_markup'])
        await app.send(data='session_link:settings')
        assert app.output['reply_markup'] == bot_keyboards.info_menu_keyboard().to_dict()
        assert app.reply_keyboard == bot_keyboards.info_menu_keyboard().to_dict()
        assert f'Synthetic client {CLIENT}' in app.output['text']
        await app.send(texts.SESSION_LINK_TEXT)
        await app.send(data='session_link:settings')
        await app.send(texts.EDIT_NAME_TEXT)
        assert app.state is State.NAME
        await app.send(texts.PROFILE_MENU_TEXT)
        await app.send(texts.SESSION_LINK_TEXT)
        await app.send(data='session_link:profile')
        assert app.state is State.PROFILE_MENU
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.CHOOSING
        assert app.output['reply_markup'] == bot_keyboards.main_menu_keyboard(CLIENT).to_dict()


@pytest.mark.asyncio
async def test_video_remains_reachable_through_profile_during_pending_transfer_but_edits_do_not(link_ui):
    with link_ui.db.get_session() as session:
        session.add(PendingReschedule(chat_id=CLIENT, payload='{}'))
        session.commit()
    async with link_ui.application() as app:
        await app.send(texts.PROFILE_MENU_TEXT)
        assert app.state is State.PROFILE_MENU
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        await app.send(texts.SESSION_LINK_TEXT)
        assert app.urls() == [URL]
        await app.send(data='session_link:settings')
        assert app.state is State.EDIT_INFO_MENU
        for action in (texts.EDIT_NAME_TEXT, texts.DELETE_ME_TEXT, texts.SINGLE_BOOKING_TEXT):
            await app.send(action)
            assert 'Предыдущее изменение записи ещё проверяется' in app.output['text']
            assert app.state is State.EDIT_INFO_MENU
    with link_ui.db.get_session() as session:
        assert session.get(PendingReschedule, CLIENT).payload == '{}'
        assert session.get(Client, CLIENT).name == f'Synthetic client {CLIENT}'
