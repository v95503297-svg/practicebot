"""Registration continuations through production PTB routes and offline APIs."""

from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
import inspect
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from scenario_support import seed_completed_meeting
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from telegram import Update
from telegram.error import TimedOut
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

from appointment_bot import bot_keyboards, texts
from appointment_bot.containers import Container
from appointment_bot.database_models import Client
from appointment_bot.handlers import (
    booking_handlers, constants as c, profile_registration_handlers as registration,
    start_handlers, subscription_handlers,
)
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler, register_update_guards
from appointment_bot.repositories import ClientRepository, RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService
from test_menu_scenarios import BOT_USER, CLIENT_ID, MenuApplication, OfflineTelegramRequest


pytestmark = pytest.mark.filterwarnings("ignore:No `JobQueue` set up:telegram.warnings.PTBUserWarning")


class OnboardingApplication(MenuApplication):
    async def send(self, text=None, *, data=None, message_id=1000, username=None, expected_error=None):
        self.update_id += 1
        user = {"id": CLIENT_ID, "is_bot": False, "first_name": "Synthetic client"}
        if username:
            user["username"] = username
        message = {"message_id": message_id, "date": 1, "from": user,
                   "chat": {"id": CLIENT_ID, "type": "private"}}
        payload = {"update_id": self.update_id}
        if data is None:
            message["text"] = text
            if text.startswith("/"):
                message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
            payload["message"] = message
        else:
            message["from"] = BOT_USER
            payload["callback_query"] = {"id": f"onboarding-{self.update_id}", "chat_instance": "offline",
                                         "from": user, "data": data, "message": message}
        await self.app.process_update(Update.de_json(payload, self.app.bot))
        assert self.errors == ([expected_error] if expected_error else [])
        self.errors.clear()  # Only the explicitly expected injected fault is consumed.
        assert not self.request.unexpected


@pytest.fixture
def onboarding_ui(booking_scenario):
    scenario = booking_scenario
    container = Container()
    container.db.override(scenario.db)
    container.booking_service.override(scenario.booking)
    modules = [booking_handlers, registration, subscription_handlers]
    originals = [(module, name, value) for module in modules
                 for name, value in vars(module).items() if inspect.isfunction(value)]
    container.wire(modules=modules)

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=scenario.db, di_container=container,
                            scheduler_service=SchedulerService(scenario.db, scenario.booking))
        register_update_guards(app, scenario.db)
        conversation = build_conversation_handler()
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, start_handlers.recover_conversation_after_restart))

        async def on_error(_update, context):
            errors.append(type(context.error).__name__)
        app.add_error_handler(on_error)
        async with app:
            yield OnboardingApplication(app, conversation, request, errors)
        assert not errors and not request.unexpected

    try:
        yield SimpleNamespace(application=application, scenario=scenario)
    finally:
        container.unwire()
        for module, name, value in originals:
            setattr(module, name, value)


def seed_profile(ui, contact):
    with ui.scenario.db.get_session() as session:
        ClientRepository(session).save(Client(chat_id=CLIENT_ID, name="Synthetic client", telegram_contact=contact))


def returning_client(ui, contact=None, *, has_name=True):
    seed_profile(ui, contact)
    seed_completed_meeting(ui.scenario, CLIENT_ID)
    if not has_name:
        with ui.scenario.db.get_session() as session:
            session.get(Client, CLIENT_ID).name = ""
            session.commit()


def stored_profile(ui):
    with ui.scenario.db.get_session() as session:
        client = session.get(Client, CLIENT_ID)
        return (client.name, client.telegram_contact) if client else None


async def start_regular(app):
    await app.send("/start")
    await app.send(texts.BOOK_SESSION_TEXT)
    await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
    await app.send(texts.CREATE_SUBSCRIPTION_TEXT)


def assert_no_schedule(ui, app):
    assert not ui.scenario.calendar.writes
    with ui.scenario.db.get_session() as session:
        assert RecurringBookingRepository(session).get_by_chat_id(CLIENT_ID) is None
    for key in (c.UD_SUBSCRIPTION_FREQUENCY_TOKEN, c.UD_SUBSCRIPTION_PREVIEW, c.UD_SUBSCRIPTION_CONFIRM_TOKEN):
        assert key not in app.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency,interval", [("weekly", 1), ("twice", 1), ("fortnightly", 2)])
@pytest.mark.parametrize("profile", ["missing_name", "missing_name_with_username", "existing"])
async def test_registration_resumes_each_frequency_and_confirms_once(onboarding_ui, frequency, interval, profile):
    ui = onboarding_ui
    expected_contact = None if profile == "missing_name" else "https://t.me/synthetic_contact"
    returning_client(ui, expected_contact if profile == "existing" else None, has_name=profile == "existing")
    ui.scenario.calendar.add_slot("first", days=2, hour=12)
    ui.scenario.calendar.add_slot("second", days=4, hour=16)
    dates = [(ui.scenario.calendar.today + dt.timedelta(days=n)).isoformat() for n in (2, 4)]
    async with ui.application() as app:
        await start_regular(app)
        if profile != "existing":
            assert app.state is State.NAME
            assert app.app.user_data[CLIENT_ID][c.UD_PENDING_DETAILS] == {c.PD_ACTION: c.ACTION_SUBSCRIPTION}
            assert_no_schedule(ui, app)
            assert not ui.scenario.calendar.requests
            await app.send("Synthetic client", username="synthetic_contact" if profile == "missing_name_with_username" else None)
        assert app.state is State.CHOOSING_SUB_FREQUENCY
        assert stored_profile(ui) == ("Synthetic client", expected_contact)
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]
        await app.click(f"sub_frequency:{frequency}:")
        assert app.state is State.CHOOSING_SUB_DATE
        await app.click(f"sub_select_date:{dates[0]}")
        await app.click("sub_time:12:00")
        if frequency == "twice":
            assert app.state is State.CHOOSING_SUB_DATE
            await app.click(f"sub_select_date:{dates[1]}")
            await app.click("sub_time:16:00")
        assert app.state is State.CONFIRMING_SUBSCRIPTION
        assert not ui.scenario.calendar.writes
        confirm, message_id = app.button("sub_booking:confirm:")
        await app.send(data=confirm, message_id=message_id)
        assert app.state is State.CHOOSING
        assert [event_id for event_id, _ in ui.scenario.calendar.writes] == ["first"]
        with ui.scenario.db.get_session() as session:
            rule = RecurringBookingRepository(session).get_by_chat_id(CLIENT_ID)
            assert rule.interval_weeks == interval and rule.anchor_date == dates[0]
            assert rule.second_time == ("16:00" if frequency == "twice" else None)
        await app.send(data=confirm, message_id=message_id)
        assert [event_id for event_id, _ in ui.scenario.calendar.writes] == ["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize("contact", [None, ""])
@pytest.mark.parametrize("flow", ["ordinary", "regular"])
@pytest.mark.parametrize("username", [None, "synthetic_contact"])
async def test_existing_profile_can_book_and_autofill_respects_explicitly_empty_contact(
        onboarding_ui, contact, flow, username):
    ui = onboarding_ui
    returning_client(ui, contact)
    ui.scenario.calendar.add_slot("available", days=2, hour=12)
    async with ui.application() as app:
        if flow == "regular":
            await app.send("/start")
            await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        await app.send(texts.CREATE_SUBSCRIPTION_TEXT if flow == "regular" else texts.SINGLE_BOOKING_TEXT,
                       username=username)
        assert app.state is (State.CHOOSING_SUB_FREQUENCY if flow == "regular" else State.DATE)
        expected = f"https://t.me/{username}" if username and contact is None else contact
        assert stored_profile(ui) == ("Synthetic client", expected)
        assert not any("username" in call["parameters"].get("text", "") for call in app.request.calls)
    # Fresh application loses transient state, not the saved identity/contact.
    async with ui.application() as app:
        await app.send(texts.SINGLE_BOOKING_TEXT)
        assert app.state is State.DATE
        assert stored_profile(ui) == ("Synthetic client", expected)


def enter_legacy_contact_step(app, action=c.ACTION_SUBSCRIPTION):
    """Simulate an in-flight old contact screen, then use the real PTB routes."""
    app.conversation._conversations[(CLIENT_ID, CLIENT_ID)] = State.TG_USERNAME_INPUT
    app.app.user_data[CLIENT_ID][c.UD_PENDING_DETAILS] = {c.PD_ACTION: action}


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["name", "contact"])
@pytest.mark.parametrize("exit_action", [texts.BACK_BUTTON_TEXT, "/start"])
async def test_back_and_start_clear_regular_onboarding_without_calendar(onboarding_ui, phase, exit_action):
    ui = onboarding_ui
    returning_client(ui, has_name=phase == "contact")
    async with ui.application() as app:
        if phase == "contact":
            await app.send("/start")
            enter_legacy_contact_step(app)
        else:
            await start_regular(app)
        await app.send(exit_action)
        if phase == "contact" and exit_action == texts.BACK_BUTTON_TEXT:
            assert app.state is State.BOOKING_MENU
            assert stored_profile(ui) == ("Synthetic client", None)
            assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]
            await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.CHOOSING
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]
        assert_no_schedule(ui, app)
        assert not ui.scenario.calendar.requests
        app.assert_main_menu()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["name", "contact"])
async def test_commit_failure_keeps_regular_intent_and_retry_can_continue(onboarding_ui, phase):
    ui = onboarding_ui
    returning_client(ui, has_name=phase == "contact")
    async with ui.application() as app:
        if phase == "contact":
            await app.send("/start")
            enter_legacy_contact_step(app)
        else:
            await start_regular(app)
        before_data, before_profile = deepcopy(app.app.user_data[CLIENT_ID]), stored_profile(ui)
        text = "Synthetic client" if phase == "name" else "@synthetic_contact"
        # Fail the actual repository commit, not the handler's repository call.
        with patch.object(Session, "commit", side_effect=SQLAlchemyError("synthetic commit failure")):
            await app.send(text, expected_error="DatabaseOperationError")
        assert app.state is (State.NAME if phase == "name" else State.TG_USERNAME_INPUT)
        assert app.app.user_data[CLIENT_ID] == before_data
        assert stored_profile(ui) == before_profile
        assert_no_schedule(ui, app)
        assert not ui.scenario.calendar.requests
        await app.send(text)
        assert app.state is State.CHOOSING_SUB_FREQUENCY


@pytest.mark.asyncio
async def test_removed_profile_during_contact_entry_cannot_unlock_regular_booking(onboarding_ui):
    ui = onboarding_ui
    seed_profile(ui, None)
    async with ui.application() as app:
        await app.send("/start")
        enter_legacy_contact_step(app)
        with ui.scenario.db.get_session() as session:
            session.delete(session.get(Client, CLIENT_ID))
            session.commit()
        await app.send("@synthetic_contact")
        assert app.state is State.NAME
        assert app.app.user_data[CLIENT_ID][c.UD_PENDING_DETAILS][c.PD_ACTION] == c.ACTION_SUBSCRIPTION
        assert stored_profile(ui) is None
        assert_no_schedule(ui, app)
        await app.send("Synthetic client", username="synthetic_contact")
        assert app.state is State.CHOOSING
        assert_no_schedule(ui, app)
        assert any("после первой встречи" in call["parameters"].get("text", "") for call in app.request.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [c.ACTION_BOOKING, c.ACTION_SUBSCRIPTION])
async def test_legacy_contact_back_keeps_saved_name_and_returns_to_booking_choices(onboarding_ui, action):
    ui = onboarding_ui
    returning_client(ui)
    ui.scenario.calendar.add_slot("available", days=2, hour=12)
    async with ui.application() as app:
        await app.send("/start")
        enter_legacy_contact_step(app, action)
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.BOOKING_MENU
        assert app.request.calls[-1]["parameters"]["reply_markup"] == bot_keyboards.booking_menu_keyboard().to_dict()
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]
        if action == c.ACTION_SUBSCRIPTION:
            await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        await app.send(texts.SINGLE_BOOKING_TEXT if action == c.ACTION_BOOKING else texts.CREATE_SUBSCRIPTION_TEXT)
        assert app.state is (State.DATE if action == c.ACTION_BOOKING else State.CHOOSING_SUB_FREQUENCY)
        assert stored_profile(ui) == ("Synthetic client", None)


@pytest.mark.asyncio
async def test_missing_name_keeps_existing_manual_contact_instead_of_telegram_username(onboarding_ui):
    ui = onboarding_ui
    returning_client(ui, "https://t.me/manual_contact", has_name=False)
    async with ui.application() as app:
        await start_regular(app)
        assert app.state is State.NAME
        await app.send("Synthetic client", username="another_username")
        assert app.state is State.CHOOSING_SUB_FREQUENCY
        assert stored_profile(ui) == ("Synthetic client", "https://t.me/manual_contact")


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["ordinary", "regular"])
async def test_name_saved_prompt_timeout_keeps_onboarding_intent(onboarding_ui, flow):
    ui = onboarding_ui
    if flow == "regular":
        returning_client(ui, has_name=False)
    async with ui.application() as app:
        if flow == "regular":
            await start_regular(app)
        else:
            await app.send(texts.SINGLE_BOOKING_TEXT)
        original = app.request.do_request
        async def fail_prompt(url, method, request_data=None, **kwargs):
            if request_data and request_data.parameters.get("text"):
                raise TimedOut()
            return await original(url, method, request_data=request_data, **kwargs)
        with patch.object(app.request, "do_request", fail_prompt):
            await app.send("Synthetic client", expected_error="TimedOut")
        action = c.ACTION_SUBSCRIPTION if flow == "regular" else c.ACTION_BOOKING
        assert app.app.user_data[CLIENT_ID][c.UD_PENDING_DETAILS] == {c.PD_ACTION: action}
        assert stored_profile(ui) == ("Synthetic client", None)
        await app.send("Synthetic client")
        assert app.state is (State.CHOOSING_SUB_FREQUENCY if flow == "regular" else State.CHOOSING)
        # Empty calendar sends ordinary booking to its no-slots/main-menu result.


@pytest.mark.asyncio
async def test_restart_rejects_old_frequency_token_and_final_name_guard_remains(onboarding_ui):
    ui = onboarding_ui
    returning_client(ui, has_name=False)
    ui.scenario.calendar.add_slot("first", days=2, hour=12)
    day = (ui.scenario.calendar.today + dt.timedelta(days=2)).isoformat()
    async with ui.application() as app:
        await start_regular(app)
        await app.send("Synthetic client", username="synthetic_contact")
        old_frequency, message_id = app.button("sub_frequency:weekly:")
        await app.send("/start")
        await app.send(data=old_frequency, message_id=message_id)
        assert app.state is State.CHOOSING
        assert_no_schedule(ui, app)
        await start_regular(app)
        await app.click("sub_frequency:weekly:")
        await app.click(f"sub_select_date:{day}")
        await app.click("sub_time:12:00")
        app.app.user_data[CLIENT_ID].pop(c.UD_NAME)
        await app.click("sub_booking:confirm:")
        assert app.state is State.CHOOSING
        assert_no_schedule(ui, app)
        assert any(call["parameters"].get("text") == texts.MSG_ERROR_SESSION_INFO_NOT_FOUND for call in app.request.calls)


@pytest.mark.asyncio
async def test_ordinary_registration_still_chooses_ordinary_date(onboarding_ui):
    ui = onboarding_ui
    ui.scenario.calendar.add_slot("ordinary", days=2, hour=12)
    async with ui.application() as app:
        await app.send(texts.SINGLE_BOOKING_TEXT)
        assert app.state is State.NAME
        await app.send("Synthetic client")
        assert app.state is State.DATE
        assert stored_profile(ui) == ("Synthetic client", None)
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]
        assert_no_schedule(ui, app)


@pytest.mark.asyncio
async def test_first_ordinary_booking_without_username_confirms_exactly_once(onboarding_ui):
    ui = onboarding_ui
    ui.scenario.calendar.add_slot("ordinary", days=2, hour=12)
    day = (ui.scenario.calendar.today + dt.timedelta(days=2)).isoformat()
    async with ui.application() as app:
        await app.send(texts.SINGLE_BOOKING_TEXT)
        await app.send("Synthetic client")
        await app.click(f"select_date:{day}")
        await app.click("select_time:12:00")
        assert app.state is State.CONFIRMING_BOOKING
        data, message_id = app.button("booking_confirm:")
        await app.send(data=data, message_id=message_id)
        assert app.state is State.CHOOSING
        assert stored_profile(ui) == ("Synthetic client", None)
        assert [event_id for event_id, _ in ui.scenario.calendar.writes] == ["ordinary"]
        await app.send(data=data, message_id=message_id)
        assert [event_id for event_id, _ in ui.scenario.calendar.writes] == ["ordinary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [c.ACTION_BOOKING, c.ACTION_SUBSCRIPTION])
async def test_legacy_contact_prompt_can_be_skipped_for_both_booking_types(onboarding_ui, action):
    ui = onboarding_ui
    returning_client(ui)
    ui.scenario.calendar.add_slot("available", days=2, hour=12)
    async with ui.application() as app:
        await app.send("/start")
        enter_legacy_contact_step(app, action)
        await app.send(texts.SKIP_USERNAME_TEXT)
        assert app.state is (State.DATE if action == c.ACTION_BOOKING else State.CHOOSING_SUB_FREQUENCY)
        assert stored_profile(ui) == ("Synthetic client", "")
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,expected_contact", [
    (texts.BACK_BUTTON_TEXT, "https://t.me/manual_contact"),
    (texts.SKIP_USERNAME_TEXT, "https://t.me/manual_contact"),
    (texts.CLEAR_CONTACT_TEXT, ""),
    ("@new_manual_contact", "https://t.me/new_manual_contact"),
])
async def test_explicit_contact_edit_from_my_data_returns_there(onboarding_ui, choice, expected_contact):
    ui = onboarding_ui
    seed_profile(ui, "https://t.me/manual_contact")
    async with ui.application() as app:
        await app.send(texts.PROFILE_MENU_TEXT)
        assert app.state is State.PROFILE_MENU
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        await app.send(texts.MY_DATA_TEXT)
        await app.click("client_data:contact:")
        assert app.state is State.TG_USERNAME_INPUT
        assert app.request.calls[-1]["parameters"]["reply_markup"] == bot_keyboards.contact_input_keyboard(editing=True).to_dict()
        await app.send("invalid contact!")
        assert app.state is State.TG_USERNAME_INPUT
        assert app.request.calls[-1]["parameters"]["reply_markup"] == bot_keyboards.contact_input_keyboard(editing=True).to_dict()
        assert stored_profile(ui) == ("Synthetic client", "https://t.me/manual_contact")
        await app.send(choice)
        assert app.state is State.CLIENT_DATA
        assert stored_profile(ui) == ("Synthetic client", expected_contact)
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]
        await app.click("client_data:back:")
        assert app.state is State.EDIT_INFO_MENU
        assert app.request.calls[-1]["parameters"]["reply_markup"] == bot_keyboards.info_menu_keyboard().to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [texts.BACK_BUTTON_TEXT, "Новое имя"])
async def test_name_edit_from_my_data_preserves_contact_and_returns_there(onboarding_ui, choice):
    ui = onboarding_ui
    seed_profile(ui, "https://t.me/manual_contact")
    async with ui.application() as app:
        await app.send(texts.MY_DATA_TEXT)
        await app.click("client_data:name:")
        assert app.state is State.NAME
        await app.send("Я")
        assert app.state is State.NAME
        assert stored_profile(ui) == ("Synthetic client", "https://t.me/manual_contact")
        await app.send(choice)
        assert app.state is State.CLIENT_DATA
        expected_name = "Synthetic client" if choice == texts.BACK_BUTTON_TEXT else choice
        assert stored_profile(ui) == (expected_name, "https://t.me/manual_contact")
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT_ID]
        assert not ui.scenario.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_contact", [None, "", "https://t.me/manual_contact"])
async def test_callback_autocapture_uses_client_username_not_bot_sender(onboarding_ui, existing_contact):
    ui = onboarding_ui
    seed_profile(ui, existing_contact)
    async with ui.application() as app:
        await app.send("/start")
        user = {"id": CLIENT_ID, "is_bot": False, "first_name": "Synthetic client", "username": "synthetic_contact"}
        update = Update.de_json({
            "update_id": 100,
            "callback_query": {
                "id": "synthetic", "from": user, "chat_instance": "offline", "data": "synthetic",
                "message": {"message_id": 1000, "date": 1, "from": BOT_USER,
                            "chat": {"id": CLIENT_ID, "type": "private"}},
            },
        }, app.app.bot)
        context = SimpleNamespace(user_data=app.app.user_data[CLIENT_ID])
        assert await registration.ensure_booking_profile(update, context, db=ui.scenario.db) is None
        expected = "https://t.me/synthetic_contact" if existing_contact is None else existing_contact
        assert stored_profile(ui) == ("Synthetic client", expected)


@pytest.mark.asyncio
async def test_autocapture_commit_failure_does_not_publish_uncommitted_contact(onboarding_ui):
    ui = onboarding_ui
    seed_profile(ui, None)
    ui.scenario.calendar.add_slot("available", days=2, hour=12)
    async with ui.application() as app:
        await app.send("/start")
        with patch.object(Session, "commit", side_effect=SQLAlchemyError("synthetic commit failure")):
            await app.send(texts.SINGLE_BOOKING_TEXT, username="synthetic_contact",
                           expected_error="DatabaseOperationError")
        assert stored_profile(ui) == ("Synthetic client", None)
        assert app.app.user_data[CLIENT_ID][c.UD_TELEGRAM_CONTACT] is None
        assert not ui.scenario.calendar.requests and not ui.scenario.calendar.writes
        await app.send(texts.SINGLE_BOOKING_TEXT, username="synthetic_contact")
        assert app.state is State.DATE
        assert stored_profile(ui) == ("Synthetic client", "https://t.me/synthetic_contact")

@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [False, True])
async def test_no_session_shows_ordinary_option_without_collecting_more_data(onboarding_ui, registered):
    ui = onboarding_ui
    if registered:
        seed_profile(ui, None)
    ui.scenario.calendar.add_slot("available", days=2)
    async with ui.application() as app:
        await app.send("/start")
        await app.send(texts.BOOK_SESSION_TEXT)
        await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        assert app.state is State.BOOKING_MENU
        assert "после первой встречи" in app.request.calls[-1]["parameters"]["text"]
        assert not ui.scenario.calendar.requests
        assert_no_schedule(ui, app)
        await app.send(texts.SINGLE_BOOKING_TEXT)
        assert app.state is (State.DATE if registered else State.NAME)


@pytest.mark.asyncio
async def test_completed_session_removed_before_confirmation_does_not_create_rule(onboarding_ui):
    ui = onboarding_ui
    returning_client(ui)
    ui.scenario.calendar.add_slot("first", days=2)
    day = (ui.scenario.calendar.today + dt.timedelta(days=2)).isoformat()
    async with ui.application() as app:
        await start_regular(app)
        await app.click("sub_frequency:weekly:")
        await app.click(f"sub_select_date:{day}")
        await app.click("sub_time:12:00")
        ui.scenario.calendar.events.pop("past-session")
        await app.click("sub_booking:confirm:")
        assert app.state is State.CHOOSING
        assert_no_schedule(ui, app)
        assert any("после первой встречи" in call["parameters"].get("text", "") for call in app.request.calls)
