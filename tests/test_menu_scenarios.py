"""Offline routing integration, not real Telegram/Google end-to-end tests.

Real Application.process_update, conversation routing, guards, SQLite and booking
services; Telegram responses and Calendar list I/O are synthetic. No polling,
scheduler, working database or credential initialization is used. This suite
checks recovery before Calendar writes, not successful booking mutations.
"""

from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import ScenarioCalendar, seed_completed_meeting
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters
from telegram.request import BaseRequest

from appointment_bot import bot_keyboards, google_calendar_client, google_calendar_services, texts
from appointment_bot.access_control import UserAccessRepository, build_access_handler
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.containers import Container
from appointment_bot.database import Client, ClientRepository, RecurringBookingRepository
from appointment_bot.database_models import PendingReschedule, RecurringBookingSkip
from appointment_bot.handlers import booking_handlers, cancellation_handlers, reminder_handlers
from appointment_bot.handlers import constants as c, common_utils, reschedule_handlers, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler
from scenario_support import _clone_scenario_database


CLIENT_ID = 2222
BOT_USER = {"id": 123, "is_bot": True, "first_name": "Offline bot", "username": "unit_test_bot"}


class OfflineTelegramRequest(BaseRequest):
    """Implement the PTB transport boundary without an HTTP client or sockets."""

    def __init__(self):
        self.calls = []
        self.unexpected = []
        self.message_id = 1000

    @property
    def read_timeout(self):
        return 1.0

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **_kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        parameters = deepcopy(request_data.parameters) if request_data else {}
        if endpoint == "getMe":
            result = BOT_USER
        elif endpoint == "answerCallbackQuery":
            result = True
        elif endpoint in {"sendMessage", "editMessageText", "editMessageReplyMarkup"}:
            self.message_id += 1
            result = {
                "message_id": parameters.get("message_id", self.message_id), "date": 1,
                "chat": {"id": int(parameters["chat_id"]), "type": "private"},
                "from": BOT_USER, "text": parameters.get("text", ""),
            }
        else:
            self.unexpected.append(endpoint)
            raise AssertionError(f"Unexpected offline Telegram method: {endpoint}")
        self.calls.append({"method": endpoint, "parameters": parameters, "result": result})
        return 200, json.dumps({"ok": True, "result": result}).encode()


class MenuApplication:
    def __init__(self, app, conversation, request, errors):
        self.app, self.conversation, self.request, self.errors = app, conversation, request, errors
        self.update_id = 0

    @property
    def state(self):
        return self.conversation._conversations.get((CLIENT_ID, CLIENT_ID))

    async def send(self, text=None, *, data=None, message_id=1000, chat_id=CLIENT_ID, chat_type="private"):
        self.update_id += 1
        user = {"id": CLIENT_ID, "is_bot": False, "first_name": "Тестовый клиент"}
        message = {"message_id": message_id, "date": 1,
                   "chat": {"id": chat_id, "type": chat_type}, "from": user}
        payload = {"update_id": self.update_id}
        if data is None:
            message["text"] = text
            if text.startswith("/"):
                message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
            payload["message"] = message
        else:
            message["from"] = BOT_USER
            payload["callback_query"] = {
                "id": f"offline-{self.update_id}", "from": user, "chat_instance": "offline",
                "data": data, "message": message,
            }
        await self.app.process_update(Update.de_json(payload, self.app.bot))
        assert not self.errors, "Routing raised an unexpected exception"
        assert not self.request.unexpected

    def button(self, prefix):
        for call in reversed(self.request.calls):
            markup = call["parameters"].get("reply_markup", {})
            for row in markup.get("inline_keyboard", []):
                for button in row:
                    if button.get("callback_data", "").startswith(prefix):
                        return button["callback_data"], call["result"]["message_id"]
        raise AssertionError(f"Expected rendered button with prefix {prefix}")

    async def click(self, prefix):
        data, message_id = self.button(prefix)
        await self.send(data=data, message_id=message_id)
        return data, message_id

    def assert_main_menu(self):
        send = next(call for call in reversed(self.request.calls) if call["method"] == "sendMessage")
        assert send["parameters"]["chat_id"] == CLIENT_ID
        assert send["parameters"]["reply_markup"] == bot_keyboards.main_menu_keyboard(CLIENT_ID).to_dict()


@pytest.fixture
def menu_scene(tmp_path, monkeypatch, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "offline-menu.sqlite3")
    day = (dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(days=2)).date().isoformat()
    with db.get_session() as session:
        ClientRepository(session).save(Client(
            chat_id=CLIENT_ID, name="Тестовый клиент", telegram_contact="https://t.me/unit_test_client",
            reminder_hours=12,
        ))
        RecurringBookingRepository(session).create_or_update(CLIENT_ID, 2, "10:00")
    seed_completed_meeting(SimpleNamespace(db=db, calendar=ScenarioCalendar()), CLIENT_ID)
    events = [
        {"id": "offline-free", "etag": '"free-v1"', "summary": settings.FREE_SLOT_SUMMARY,
         "start": {"dateTime": f"{day}T12:00:00+03:00"},
         "end": {"dateTime": f"{day}T13:00:00+03:00"}},
        {"id": "offline-owned", "etag": '"owned-v1"', "summary": "Клиент записан (Тестовый клиент)",
         "start": {"dateTime": f"{day}T10:00:00+03:00"},
         "end": {"dateTime": f"{day}T11:00:00+03:00"},
         "extendedProperties": {"private": {"telegram_chat_id": str(CLIENT_ID), "booking_origin": "manual"}}},
    ]

    async def list_events(parameters, **_kwargs):
        result = events
        if parameters.get("privateExtendedProperty"):
            owner = parameters["privateExtendedProperty"].partition("=")[2]
            result = [event for event in result if event.get("extendedProperties", {}).get("private", {}).get(
                "telegram_chat_id") == owner]
        if parameters.get("q"):
            result = [event for event in result if event["summary"] == parameters["q"]]
        for parameter, comparison in (("timeMin", lambda a, b: a >= b), ("timeMax", lambda a, b: a < b)):
            if parameters.get(parameter):
                boundary = dt.datetime.fromisoformat(parameters[parameter])
                result = [event for event in result if comparison(
                    dt.datetime.fromisoformat(event["start"]["dateTime"]), boundary,
                )]
        return deepcopy(result)

    listing = AsyncMock(side_effect=list_events)
    monkeypatch.setattr(google_calendar_services, "_list_events", listing)
    # The real BookingService remains wired. Any unexpected gateway access fails
    # before credentials or a network client can be initialized, even if caught.
    gateway = AsyncMock(side_effect=AssertionError("Unexpected Calendar gateway access"))
    monkeypatch.setattr(google_calendar_client, "get_valid_token", gateway)
    container = Container()
    container.db.override(db)
    from appointment_bot.handlers import subscription_handlers
    wired_modules = [booking_handlers, cancellation_handlers, reminder_handlers, subscription_handlers]
    original_functions = [(module, name, function) for module in wired_modules
                          for name, function in inspect.getmembers(module, inspect.isfunction)]
    container.wire(modules=wired_modules)

    @asynccontextmanager
    async def application():
        request = OfflineTelegramRequest()
        errors = []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=db, di_container=container)
        conversation = build_conversation_handler()
        app.add_handler(common_utils.build_private_chat_guard(), group=-109)
        app.add_handler(build_access_handler(db), group=-100)
        app.add_handler(reschedule_handlers.build_pending_reschedule_guard(db), group=-90)
        app.add_handler(conversation)
        # Same ordered recovery handlers as main(), without starting main/polling.
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, start_handlers.recover_conversation_after_restart))

        async def error_handler(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(error_handler)
        async with app:
            yield MenuApplication(app, conversation, request, errors)
        assert not errors
        assert not request.unexpected

    def database_state():
        with db.get_session() as session:
            client = ClientRepository(session).get_by_id(CLIENT_ID)
            rule = RecurringBookingRepository(session).get_by_chat_id(CLIENT_ID)
            return (client.name, client.telegram_contact, client.reminder_hours,
                    rule.id, rule.day_of_week, rule.time,
                    session.query(PendingReschedule).count(), session.query(RecurringBookingSkip).count())

    before = database_state()
    try:
        yield SimpleNamespace(application=application, db=db, day=day, listing=listing, gateway=gateway,
                              database_state=database_state, before=before)
        gateway.assert_not_awaited()
        assert database_state() == before
    finally:
        container.unwire()
        # DI unwire clears providers but leaves newly wrapped module exports.
        # Restore identities too, so this fixture cannot change facade contracts
        # or the result of a later test through collection/execution order.
        for module, name, function in original_functions:
            setattr(module, name, function)
        db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    "booking_confirm:deadbeef", "cancel_one:confirm:deadbeef", "cancel_all:confirm:deadbeef",
    "move:confirm:0123456789abcdef", "sub_booking:confirm:deadbeef",
    "subscription_delete:confirm:deadbeef", "delete_confirm:all:deadbeef",
])
async def test_cold_application_rejects_replayed_dangerous_buttons_then_recovers_menu(menu_scene, data):
    s = menu_scene
    async with s.application() as driver:
        assert not driver.app.user_data and driver.state is None
        for _ in range(2):
            await driver.send(data=data)
            driver.assert_main_menu()
        s.listing.assert_not_awaited()
        # The new reply keyboard works without requiring /start, and reloads
        # the real persisted profile instead of re-registering the client.
        await driver.send(text=texts.SET_REMINDER_TEXT)
        assert driver.state is State.SETTING_REMINDER
        assert driver.app.user_data[CLIENT_ID][c.UD_NAME] == "Тестовый клиент"
        token = driver.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await driver.click(f"reminder:{token}:back")
        assert driver.state is State.EDIT_INFO_MENU
        await driver.send(text=texts.BACK_BUTTON_TEXT)
        assert driver.state is State.PROFILE_MENU
        await driver.send(text=texts.BACK_BUTTON_TEXT)
        driver.assert_main_menu()


async def open_preview(driver, scene, flow):
    if flow == "booking":
        await driver.send(text=texts.BOOK_SESSION_TEXT)
        assert driver.state is State.BOOKING_MENU
        await driver.send(text=texts.SINGLE_BOOKING_TEXT)
        assert driver.state is State.DATE
        await driver.click(f"select_date:{scene.day}")
        assert driver.state is State.TIME
        await driver.click("select_time:12:00")
        assert driver.state is State.CONFIRMING_BOOKING
        return driver.button("booking_confirm:")
    await driver.send(text=texts.CANCEL_SESSION_TEXT)
    assert driver.state is State.CANCEL_DATE
    await driver.click("select_cancel:")
    assert driver.state is State.CONFIRMING_CANCELLATION
    return driver.button("cancel_one:confirm:")


@pytest.mark.asyncio
async def test_new_booking_submenu_routes_both_types_and_returns_locally(menu_scene):
    async with menu_scene.application() as driver:
        await driver.send(text=texts.BOOK_SESSION_TEXT)
        assert driver.state is State.BOOKING_MENU
        menu_scene.listing.assert_not_awaited()
        await driver.send(text=texts.MANAGE_SUBSCRIPTION_TEXT)
        assert driver.state is State.MANAGE_SUBSCRIPTION
        await driver.send(text=texts.BACK_BUTTON_TEXT)
        assert driver.state is State.BOOKING_MENU
        await driver.send(text=texts.BACK_BUTTON_TEXT)
        assert driver.state is State.CHOOSING
        driver.assert_main_menu()
        await driver.send(text=texts.BOOK_SESSION_TEXT)
        await driver.send(text=texts.SINGLE_BOOKING_TEXT)
        assert driver.state is State.DATE


@pytest.mark.asyncio
@pytest.mark.parametrize('label', [texts.SINGLE_BOOKING_TEXT, 'Записаться на сессию'])
async def test_ordinary_booking_choice_works_after_lost_state(menu_scene, label):
    async with menu_scene.application() as driver:
        await driver.send(text=label)
        assert driver.state is State.DATE


def visible_reply_keyboard(request):
    for call in reversed(request.calls):
        markup = call['parameters'].get('reply_markup', {})
        if markup.get('remove_keyboard'):
            return None
        if 'keyboard' in markup:
            return markup['keyboard']
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("menu_label", [texts.PROFILE_MENU_TEXT, texts.THERAPIST_ABOUT_TEXT, texts.CONTACT_DETAILS_TEXT])
@pytest.mark.parametrize("callback,state,exit_callback", [
    ("waitlist:open", State.CHOOSING, "waitlist:close"),
    ("waitlist:edit", State.WAITLIST_CONFIG, "waitlist:discard:"),
    ("waitlist:book", State.DATE, "cancel_to_main_menu"),
    ("recurring_pause:new", State.RECURRING_PAUSE_CONFIG, "recurring_pause:back"),
])
async def test_saved_waitlist_and_pause_buttons_replace_unrelated_reply_keyboard(
        menu_scene, menu_label, callback, state, exit_callback):
    """Old inline entries must not retain profile/contact/therapist Back actions."""
    async with menu_scene.application() as driver:
        driver.app.bot_data["waitlist"] = SimpleNamespace(get=lambda _chat_id: None)
        driver.app.bot_data["scheduler_service"] = SimpleNamespace(
            pauses=SimpleNamespace(status=lambda _chat_id: None),
        )
        await driver.send(menu_label)
        assert visible_reply_keyboard(driver.request) is not None
        await driver.send(data=callback)
        assert driver.state is state
        assert visible_reply_keyboard(driver.request) == (
            bot_keyboards.main_menu_keyboard(CLIENT_ID).to_dict()["keyboard"]
            if state is State.CHOOSING else None
        )
        await driver.click(exit_callback)
        assert driver.state is State.CHOOSING
        assert visible_reply_keyboard(driver.request) == bot_keyboards.main_menu_keyboard(CLIENT_ID).to_dict()["keyboard"]
        assert menu_scene.database_state() == menu_scene.before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["booking_time:", "booking_date:"])
async def test_ordinary_confirm_can_edit_day_or_time_without_stale_keyboard(menu_scene, change):
    async with menu_scene.application() as driver:
        confirm, message_id = await open_preview(driver, menu_scene, 'booking')
        assert visible_reply_keyboard(driver.request) is None
        markup = driver.request.calls[-1]['parameters']['reply_markup']['inline_keyboard']
        assert [button['text'] for row in markup for button in row] == [
            '✅ Подтвердить запись', 'Другая дата', 'Другое время', 'Не записываться',
        ]
        await driver.click(change)
        if change == 'booking_time:':
            assert driver.state is State.TIME
            assert visible_reply_keyboard(driver.request) is None
            await driver.click('booking_back_dates')
        assert driver.state is State.DATE
        await driver.click('cancel_to_main_menu')
        assert driver.state is State.CHOOSING
        driver.assert_main_menu()
        await driver.send(data=confirm, message_id=message_id)
        assert driver.state is State.CHOOSING
        assert menu_scene.database_state() == menu_scene.before


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["booking", "cancellation"])
@pytest.mark.parametrize("interruption", ["menu", "user_data_loss", "application_restart"])
async def test_real_preview_cannot_be_confirmed_after_interrupted_conversation(menu_scene, flow, interruption):
    s = menu_scene
    async with s.application() as driver:
        data, message_id = await open_preview(driver, s, flow)
        assert s.database_state() == s.before
        read_count = s.listing.await_count
        if interruption == "application_restart":
            pass  # The following fresh Application has neither user_data nor conversation state.
        else:
            if interruption == "menu":
                await driver.send(text=texts.CONTACT_MENU_TEXT)
                assert driver.state is State.THERAPIST_CONTACT_MENU
            else:
                driver.app.user_data[CLIENT_ID].clear()
            for _ in range(2):
                await driver.send(data=data, message_id=message_id)
                assert driver.state is State.CHOOSING
                driver.assert_main_menu()
            assert s.listing.await_count == read_count
    if interruption == "application_restart":
        async with s.application() as restarted:
            assert not restarted.app.user_data and restarted.state is None
            for _ in range(2):
                await restarted.send(data=data, message_id=message_id)
                restarted.assert_main_menu()
            assert s.listing.await_count == read_count


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["booking", "cancellation"])
async def test_block_imposed_after_preview_wins_before_confirmation_routing(menu_scene, flow):
    s = menu_scene
    async with s.application() as driver:
        data, message_id = await open_preview(driver, s, flow)
        reads = s.listing.await_count
        with s.db.get_session() as session:
            UserAccessRepository(session).set_blocked(CLIENT_ID, True, expected=False, actor=settings.ADMIN_IDS[0])
        for _ in range(2):
            count = len(driver.request.calls)
            await driver.send(data=data, message_id=message_id)
            new_calls = driver.request.calls[count:]
            assert [call["method"] for call in new_calls] == ["answerCallbackQuery"]
            assert "ограничен" in new_calls[0]["parameters"]["text"]
            assert not driver.app.user_data[CLIENT_ID]
        assert s.listing.await_count == reads


@pytest.mark.asyncio
@pytest.mark.parametrize("label", [texts.SET_REMINDER_TEXT, "🔔 Настроить напоминания"])
async def test_current_and_legacy_reminder_buttons_restore_same_main_menu_after_back(menu_scene, label):
    async with menu_scene.application() as driver:
        await driver.send(text=label)
        assert driver.state is State.SETTING_REMINDER
        token = driver.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await driver.click(f"reminder:{token}:back")
        assert driver.state is State.EDIT_INFO_MENU
        latest = next(call for call in reversed(driver.request.calls) if call['method'] == 'sendMessage')
        assert latest['parameters']['reply_markup'] == bot_keyboards.info_menu_keyboard().to_dict()
        # A second old Back callback is routed to safe recovery, not an old menu.
        await driver.send(data="set_reminder:back")
        driver.assert_main_menu()
        await driver.send(text=texts.CONTACT_MENU_TEXT)
        assert driver.state is State.THERAPIST_CONTACT_MENU


@pytest.mark.asyncio
@pytest.mark.parametrize("entry, expected", [
    ("next_booking:book", State.DATE), ("next_booking:regular", State.CHOOSING_SUB_FREQUENCY),
])
async def test_empty_appointments_offer_direct_booking_and_keep_keyboard_consistent(menu_scene, monkeypatch, entry, expected):
    monkeypatch.setattr(google_calendar_services, "get_user_appointments", AsyncMock(return_value=([], {})))
    async with menu_scene.application() as driver:
        await driver.send(texts.VIEW_SESSIONS_TEXT)
        assert driver.state is State.VIEWING_APPOINTMENTS
        output = driver.request.calls[-1]["parameters"]
        title = output["text"].splitlines()[0]
        assert output["entities"] == [{"type": "bold", "offset": 0, "length": len(title.encode("utf-16-le")) // 2}]
        await driver.click(entry)
        assert driver.state is expected
        assert visible_reply_keyboard(driver.request) is None
        assert menu_scene.database_state() == menu_scene.before
