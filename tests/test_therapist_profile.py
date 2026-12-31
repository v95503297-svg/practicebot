"""Therapist information navigation through an offline Telegram application."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import bot_keyboards, google_calendar_client, google_calendar_services, texts
from appointment_bot import therapist_profile
from appointment_bot.access_control import UserAccessRepository, build_access_handler
from appointment_bot.config import settings
from appointment_bot.database import Client, ClientRepository
from appointment_bot.handlers import constants as c, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler
from scenario_support import _clone_scenario_database
from test_menu_scenarios import BOT_USER, OfflineTelegramRequest


CLIENT_ID = 2222


@pytest.fixture
def therapist_ui(tmp_path, monkeypatch, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "therapist-menu.sqlite3")
    with db.get_session() as session:
        ClientRepository(session).save(Client(
            chat_id=CLIENT_ID, name="Тестовый клиент", telegram_contact="https://t.me/test_client",
        ))
    calendar = AsyncMock(side_effect=AssertionError("Information pages must not access Calendar"))
    token = AsyncMock(side_effect=AssertionError("Information pages must not load Calendar credentials"))
    monkeypatch.setattr(google_calendar_services, "_list_events", calendar)
    monkeypatch.setattr(google_calendar_client, "get_valid_token", token)

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=db, di_container=SimpleNamespace(db=lambda: db))
        conversation = build_conversation_handler()
        app.add_handler(build_access_handler(db), group=-100)
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))

        async def error_handler(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(error_handler)
        sequence = 0

        async def send(text=None, *, data=None, chat_id=CLIENT_ID, chat_type="private"):
            nonlocal sequence
            sequence += 1
            user = {"id": CLIENT_ID, "is_bot": False, "first_name": "Тестовый клиент"}
            message = {"message_id": 1000, "date": 1, "from": user,
                       "chat": {"id": chat_id, "type": chat_type}}
            payload = {"update_id": sequence}
            if data is None:
                message["text"] = text
                if text.startswith("/"):
                    message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
                payload["message"] = message
            else:
                message["from"] = BOT_USER
                payload["callback_query"] = {"id": f"therapist-{sequence}", "chat_instance": "offline",
                                             "from": user, "data": data, "message": message}
            await app.process_update(Update.de_json(payload, app.bot))
            assert errors == []
            assert request.unexpected == []

        def last_message():
            return next(call["parameters"] for call in reversed(request.calls) if call["method"] == "sendMessage")

        def keyboard():
            return [[button["text"] for button in row]
                    for row in last_message().get("reply_markup", {}).get("keyboard", [])]

        def button(prefix):
            for call in reversed(request.calls):
                for row in call["parameters"].get("reply_markup", {}).get("inline_keyboard", []):
                    for item in row:
                        if item.get("callback_data", "").startswith(prefix):
                            return item["callback_data"]
            raise AssertionError(f"Missing rendered callback: {prefix}")

        async with app:
            yield SimpleNamespace(app=app, send=send, request=request, keyboard=keyboard,
                                  last_message=last_message, button=button,
                                  restore_state=lambda state: conversation._conversations.__setitem__(
                                      (CLIENT_ID, CLIENT_ID), state),
                                  state=lambda: conversation._conversations.get((CLIENT_ID, CLIENT_ID)))
        assert errors == []
        # All replies remain in the chat that opened the page, never a therapist notification.
        assert not any(call["parameters"].get("text", "").startswith("✉️ Обратная связь от клиента")
                       for call in request.calls)

    try:
        yield SimpleNamespace(application=application, db=db)
        calendar.assert_not_awaited()
        token.assert_not_awaited()
        with db.get_session() as session:
            client = ClientRepository(session).get_by_id(CLIENT_ID)
            assert (client.name, client.telegram_contact) == ("Тестовый клиент", "https://t.me/test_client")
    finally:
        db.engine.dispose()


def assert_root(driver):
    assert driver.state() is State.THERAPIST_CONTACT_MENU
    assert driver.keyboard() == [[texts.THERAPIST_EDUCATION_TEXT], [texts.THERAPIST_ABOUT_TEXT],
                                 [texts.THERAPIST_FORMAT_TEXT], [texts.CONTACT_DETAILS_TEXT],
                                 [texts.BACK_BUTTON_TEXT]]
    assert texts.CONTACT_MENU_TEXT == "О терапевте, формат работы, контакты"
    assert texts.BOT_CONTACT_MESSAGE_FINAL not in driver.last_message()["text"]


def assert_main_menu(driver):
    assert driver.state() is State.CHOOSING
    assert driver.last_message()["reply_markup"] == bot_keyboards.main_menu_keyboard(CLIENT_ID).to_dict()


def assert_contacts(driver):
    card = driver.last_message()
    assert texts.BOT_CONTACT_MESSAGE_FINAL in card["text"]
    if therapist_profile.TELEGRAM_CHANNEL_URL:
        assert "📢 Telegram-канал: " + therapist_profile.TELEGRAM_CHANNEL_URL in card["text"]
    else:
        assert "Telegram-канал" not in card["text"]
    assert card.get("parse_mode") is None and card["chat_id"] == CLIENT_ID
    assert driver.keyboard() == [[texts.FEEDBACK_TEXT], [texts.BACK_BUTTON_TEXT]]


@pytest.mark.asyncio
async def test_therapist_pages_open_directly_and_back_returns_to_flat_root(therapist_ui):
    async with therapist_ui.application() as driver:
        await driver.send(texts.CONTACT_MENU_TEXT)
        assert_root(driver)
        for label, content, other in (
            (texts.THERAPIST_ABOUT_TEXT, therapist_profile.ABOUT_TEXT, therapist_profile.EDUCATION_TEXT),
            (texts.THERAPIST_EDUCATION_TEXT, therapist_profile.EDUCATION_TEXT, therapist_profile.ABOUT_TEXT),
            (texts.THERAPIST_FORMAT_TEXT, therapist_profile.FORMAT_AND_COST_TEXT, therapist_profile.ABOUT_TEXT),
        ):
            await driver.send(label)
            assert driver.state() is State.THERAPIST_PAGE
            assert content in driver.last_message()["text"]
            assert other not in driver.last_message()["text"]
            assert driver.last_message().get("parse_mode") is None
            assert driver.keyboard() == [[texts.BACK_BUTTON_TEXT]]
            await driver.send(texts.BACK_BUTTON_TEXT)
            assert_root(driver)
        await driver.send(texts.BACK_BUTTON_TEXT)
        assert_main_menu(driver)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["THERAPIST_ABOUT_TEXT", "THERAPIST_EDUCATION_TEXT", "THERAPIST_FORMAT_TEXT"])
async def test_unknown_input_on_leaf_keeps_back_navigation_to_flat_root(therapist_ui, label):
    async with therapist_ui.application() as driver:
        await driver.send(getattr(texts, label))
        await driver.send("Что дальше?")
        assert driver.state() is State.THERAPIST_PAGE
        assert driver.keyboard() == [[texts.BACK_BUTTON_TEXT]]
        assert "О терапевте, формат работы, контакты" in driver.last_message()["text"]
        await driver.send(texts.BACK_BUTTON_TEXT)
        assert_root(driver)


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT, "Старая панель"])
async def test_legacy_therapist_submenu_state_recovers_to_flat_root(therapist_ui, message):
    async with therapist_ui.application() as driver:
        await driver.send(texts.CONTACT_MENU_TEXT)
        driver.restore_state(State.THERAPIST_MENU)
        await driver.send(message)
        assert_root(driver)


@pytest.mark.asyncio
async def test_contacts_and_feedback_keep_their_own_branch_and_parent_navigation(therapist_ui):
    async with therapist_ui.application() as driver:
        await driver.send(texts.CONTACT_MENU_TEXT)
        await driver.send(texts.CONTACT_DETAILS_TEXT)
        assert driver.state() is State.CONTACT_MENU
        assert_contacts(driver)
        await driver.send(texts.FEEDBACK_TEXT)
        assert driver.state() is State.FEEDBACK_INPUT
        await driver.send(texts.BACK_BUTTON_TEXT)
        assert driver.state() is State.CONTACT_MENU
        assert_contacts(driver)
        await driver.send(texts.BACK_BUTTON_TEXT)
        assert_root(driver)
        await driver.send(texts.BACK_BUTTON_TEXT)
        assert_main_menu(driver)
        assert c.UD_FEEDBACK not in driver.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("label,state_name", [
    ("CONTACT_MENU_TEXT", "THERAPIST_CONTACT_MENU"),
    ("LEGACY_FORMAT_CONTACT_MENU_TEXT", "THERAPIST_CONTACT_MENU"),
    ("LEGACY_THERAPIST_CONTACT_MENU_TEXT", "THERAPIST_CONTACT_MENU"),
    ("THERAPIST_MENU_TEXT", "THERAPIST_CONTACT_MENU"),
    ("THERAPIST_ABOUT_TEXT", "THERAPIST_PAGE"),
    ("THERAPIST_EDUCATION_TEXT", "THERAPIST_PAGE"),
    ("THERAPIST_FORMAT_TEXT", "THERAPIST_PAGE"),
    ("CONTACT_DETAILS_TEXT", "CONTACT_MENU"),
    ("LEGACY_CONTACT_MENU_TEXT", "CONTACT_MENU"),
    ("BOT_CONTACT_BUTTON_TEXT_FINAL", "CONTACT_MENU"),
])
async def test_current_and_legacy_reply_buttons_work_after_cold_start(therapist_ui, label, state_name):
    async with therapist_ui.application() as driver:
        assert not driver.app.user_data and driver.state() is None
        await driver.send(getattr(texts, label))
        assert driver.state() is getattr(State, state_name)
        assert driver.last_message()["chat_id"] == CLIENT_ID
        if label == "THERAPIST_FORMAT_TEXT":
            assert therapist_profile.FORMAT_AND_COST_TEXT in driver.last_message()["text"]
        if state_name == "CONTACT_MENU":
            assert_contacts(driver)
        if state_name in ("CONTACT_MENU", "THERAPIST_PAGE"):
            await driver.send(texts.BACK_BUTTON_TEXT)
        assert_root(driver)


@pytest.mark.asyncio
async def test_channel_link_preserves_configured_direct_contact(therapist_ui, monkeypatch):
    monkeypatch.setattr(therapist_profile, "TELEGRAM_CHANNEL_URL", "https://t.me/test_channel")
    monkeypatch.setattr(texts, "BOT_CONTACT_MESSAGE_FINAL", "Связаться с терапевтом: @custom_contact")
    async with therapist_ui.application() as driver:
        await driver.send(texts.CONTACT_DETAILS_TEXT)
        assert_contacts(driver)
        assert therapist_profile.TELEGRAM_CHANNEL_URL == "https://t.me/test_channel"
        assert driver.state() is State.CONTACT_MENU


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_label", ["CONTACT_MENU_TEXT", "LEGACY_THERAPIST_CONTACT_MENU_TEXT", "THERAPIST_FORMAT_TEXT"])
async def test_opening_information_discards_feedback_preview_and_old_send_is_inert(therapist_ui, entry_label):
    async with therapist_ui.application() as driver:
        await driver.send("/feedback")
        await driver.send("Черновик, который не нужно отправлять.")
        assert driver.state() is State.FEEDBACK_CONFIRM
        old_confirmation = driver.button("feedback:send:")
        assert c.UD_FEEDBACK in driver.app.user_data[CLIENT_ID]
        await driver.send(getattr(texts, entry_label))
        if entry_label == "THERAPIST_FORMAT_TEXT":
            assert driver.state() is State.THERAPIST_PAGE
            assert therapist_profile.FORMAT_AND_COST_TEXT in driver.last_message()["text"]
            assert c.UD_FEEDBACK not in driver.app.user_data[CLIENT_ID]
            await driver.send(texts.BACK_BUTTON_TEXT)
        assert_root(driver)
        assert c.UD_FEEDBACK not in driver.app.user_data[CLIENT_ID]
        await driver.send(texts.THERAPIST_ABOUT_TEXT)
        await driver.send(data=old_confirmation)
        assert_main_menu(driver)
        assert c.UD_FEEDBACK not in driver.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["CONTACT_MENU_TEXT", "THERAPIST_MENU_TEXT", "THERAPIST_ABOUT_TEXT",
                                  "THERAPIST_EDUCATION_TEXT", "CONTACT_DETAILS_TEXT",
                                  "LEGACY_THERAPIST_CONTACT_MENU_TEXT", "THERAPIST_FORMAT_TEXT"])
async def test_group_cannot_open_private_information_or_erase_private_draft(therapist_ui, label):
    async with therapist_ui.application() as driver:
        await driver.send("/feedback")
        await driver.send("Личный черновик")
        draft = dict(driver.app.user_data[CLIENT_ID][c.UD_FEEDBACK])
        count = len(driver.request.calls)
        await driver.send(getattr(texts, label), chat_id=-100, chat_type="supergroup")
        assert driver.state() is State.FEEDBACK_CONFIRM
        assert driver.app.user_data[CLIENT_ID][c.UD_FEEDBACK] == draft
        for call in driver.request.calls[count:]:
            message = call["parameters"].get("text", "")
            assert therapist_profile.ABOUT_TEXT not in message
            assert therapist_profile.EDUCATION_TEXT not in message
            assert therapist_profile.FORMAT_AND_COST_TEXT not in message
            assert texts.BOT_CONTACT_MESSAGE_FINAL not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["CONTACT_MENU_TEXT", "LEGACY_THERAPIST_CONTACT_MENU_TEXT", "THERAPIST_FORMAT_TEXT"])
async def test_blocked_client_cannot_open_new_information_entry(therapist_ui, label):
    with therapist_ui.db.get_session() as session:
        UserAccessRepository(session).set_blocked(CLIENT_ID, True, expected=False, actor=settings.ADMIN_IDS[0])
    async with therapist_ui.application() as driver:
        await driver.send(getattr(texts, label))
        assert driver.state() is None
        assert "ограничен" in driver.last_message()["text"]
        assert "keyboard" not in driver.last_message().get("reply_markup", {})


def test_profile_pages_keep_navigation_and_telegram_limits():
    assert texts.LEGACY_THERAPIST_CONTACT_MENU_TEXT == "ℹ️ О терапевте и контакты"
    assert texts.THERAPIST_FORMAT_TEXT == "Формат и стоимость работы"
    for content in (therapist_profile.ABOUT_TEXT, therapist_profile.EDUCATION_TEXT,
                    therapist_profile.FORMAT_AND_COST_TEXT):
        assert content.strip() and len(content.encode("utf-16-le")) // 2 <= 4096
