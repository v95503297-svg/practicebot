"""После завершения сценариев возвращается актуальное меню, включая кнопку админа."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import ReplyKeyboardMarkup, Update
from telegram.error import BadRequest

from appointment_bot import bot_keyboards as keyboards, texts
from appointment_bot.config import settings
from appointment_bot.handlers import (
    appointment_handlers, booking_handlers, cancellation_handlers, profile_edit_handlers,
    profile_registration_handlers, reminder_handlers, start_handlers, subscription_handlers,
)
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler


@pytest.fixture(params=[2222, settings.ADMIN_IDS[0]], ids=["client", "admin"])
def scenario(request):
    chat_id = request.param
    message = SimpleNamespace(text=texts.BACK_BUTTON_TEXT, reply_text=AsyncMock(), chat=SimpleNamespace(id=chat_id))
    query = SimpleNamespace(message=message, data="set_reminder:back", answer=AsyncMock(),
                            edit_message_text=AsyncMock())
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=chat_id, type="private"),
                              effective_user=SimpleNamespace(id=chat_id), message=message, effective_message=message,
                              callback_query=query)
    context = SimpleNamespace(
        user_data={c.UD_NAME: "Анна", c.UD_TELEGRAM_CONTACT: "@example"},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )
    return SimpleNamespace(chat_id=chat_id, message=message, query=query, update=update, context=context)


def assert_menu(markup, chat_id):
    assert isinstance(markup, ReplyKeyboardMarkup)
    rows = [[button.text for button in row] for row in markup.keyboard]
    assert rows[:3] == [
        [texts.BOOK_SESSION_TEXT, texts.VIEW_SESSIONS_TEXT],
        [texts.THERAPY_MENU_TEXT, texts.PROFILE_MENU_TEXT],
        [texts.CONTACT_MENU_TEXT],
    ]
    assert rows[3:] == ([[texts.ADMIN_MENU_TEXT]] if chat_id in settings.ADMIN_IDS else [])
    assert markup.is_persistent and not markup.one_time_keyboard


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [2222], indirect=True, ids=["client"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_reminder_inline_back_restores_menu_and_clears_temporary_data(scenario, legacy, mocker):
    # Settings Back is role-independent; main-menu tests retain both roles.
    s = scenario
    s.query.data = "set_reminder:back" if legacy else "reminder:dashboard:back"
    s.context.user_data[c.UD_REMINDER_SETTINGS] = {"token": "dashboard", "slot": None}
    s.context.user_data[c.UD_PENDING_DETAILS] = {"action": "old"}
    save = mocker.patch.object(reminder_handlers, "_update_user_reminder_hours")
    assert await reminder_handlers.handle_reminder_hour_selection(s.update, s.context) == State.EDIT_INFO_MENU
    assert s.message.reply_text.await_args.kwargs["reply_markup"] == keyboards.info_menu_keyboard()
    assert c.UD_PENDING_DETAILS not in s.context.user_data
    assert c.UD_REMINDER_SETTINGS not in s.context.user_data
    assert c.UD_NAME not in s.context.user_data  # Missing DB must not retain a stale profile.
    save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["hours:6", "off"])
async def test_missing_profile_during_reminder_edit_restores_main_menu(scenario, action, mocker):
    s = scenario
    s.query.data = f"reminder:editor:{action}"
    s.context.user_data[c.UD_REMINDER_SETTINGS] = {"token": "editor", "slot": 1}
    mocker.patch.object(reminder_handlers, "_current_reminders", return_value=None)
    mocker.patch.object(reminder_handlers, "_update_user_reminder_hours", return_value=False)
    assert await reminder_handlers.handle_reminder_hour_selection(s.update, s.context) == State.CHOOSING
    assert_menu(s.context.bot.send_message.await_args.kwargs["reply_markup"], s.chat_id)
    assert c.UD_REMINDER_SETTINGS not in s.context.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [2222], indirect=True, ids=["client"])
async def test_reminder_back_restores_menu_even_if_old_message_cannot_be_edited(scenario, mocker):
    s = scenario
    s.query.edit_message_text.side_effect = BadRequest("Message can't be edited")
    save = mocker.patch.object(reminder_handlers, "_update_user_reminder_hours")
    assert await reminder_handlers.handle_reminder_hour_selection(s.update, s.context) == State.EDIT_INFO_MENU
    assert s.message.reply_text.await_args.kwargs["reply_markup"] == keyboards.info_menu_keyboard()
    save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", [2222], indirect=True, ids=["client"])
@pytest.mark.parametrize("value", [texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT])
async def test_reminder_text_back_restores_menu(scenario, value, mocker):
    s = scenario
    s.message.text = value
    s.context.user_data[c.UD_REMINDER_SETTINGS] = {"token": "dashboard", "slot": None}
    save = mocker.patch.object(reminder_handlers, "_update_user_reminder_hours")
    assert await reminder_handlers.handle_reminder_hour_text_input(s.update, s.context) == State.EDIT_INFO_MENU
    assert s.message.reply_text.await_args.kwargs["reply_markup"] == keyboards.info_menu_keyboard()
    assert c.UD_REMINDER_SETTINGS not in s.context.user_data
    save.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["limit", "empty", "calendar_error"])
@pytest.mark.parametrize("recurring", [False, True])
async def test_no_booking_can_be_created_returns_to_main_menu(scenario, reason, recurring, mocker):
    s = scenario
    service = SimpleNamespace(check_booking_limit=AsyncMock(return_value=reason == "limit"))
    search = mocker.patch.object(booking_handlers.gc_services, "get_free_slots_for_date_range",
                                new_callable=AsyncMock, return_value={})
    if reason == "calendar_error":
        search.side_effect = booking_handlers.gc_services.CalendarServiceError("test")
    if recurring:
        s.message.text = texts.CREATE_SUBSCRIPTION_TEXT
        mocker.patch.object(subscription_handlers.meeting_history, "completed_session", new_callable=AsyncMock, return_value=True)
        mocker.patch.object(subscription_handlers, "_has_recurring_subscription", return_value=False)
        state = await subscription_handlers.handle_manage_subscription_choice(s.update, s.context, booking_service=service)
        if reason != "limit":
            assert state is State.CHOOSING_SUB_FREQUENCY
            s.query.data = f"sub_frequency:weekly:{s.context.user_data[c.UD_SUBSCRIPTION_FREQUENCY_TOKEN]}"
            state = await subscription_handlers.handle_sub_frequency_selection(s.update, s.context)
    else:
        state = await booking_handlers.initiate_date_selection_for_booking(s.update, s.context, booking_service=service)
    assert state == State.CHOOSING
    reply = s.context.bot.send_message if recurring else s.message.reply_text
    assert_menu(reply.await_args.kwargs["reply_markup"], s.chat_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("calendar_error", [False, True])
async def test_cancellation_without_appointments_returns_to_main_menu(scenario, calendar_error, mocker):
    s = scenario
    search = mocker.patch.object(cancellation_handlers.gc_services, "get_user_appointments",
                                new_callable=AsyncMock, return_value=([], {}))
    if calendar_error:
        search.side_effect = cancellation_handlers.gc_services.CalendarServiceError("test")
    assert await cancellation_handlers.initiate_cancel_flow(s.update, s.context) == State.CHOOSING
    assert_menu(s.message.reply_text.await_args.kwargs["reply_markup"], s.chat_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["profile", "subscription", "registration", "legacy_menu", "legacy_button"])
async def test_back_from_other_sections_and_old_menu_restores_current_keyboard(scenario, flow):
    s = scenario
    if flow == "profile":
        state = await profile_edit_handlers.handle_edit_info_menu_choice(s.update, s.context)
        assert state is State.PROFILE_MENU
        assert s.message.reply_text.await_args.kwargs['reply_markup'] == keyboards.profile_menu_keyboard()
        state = await profile_edit_handlers.handle_profile_menu_choice(s.update, s.context)
        assert state is State.CHOOSING
        assert_menu(s.context.bot.send_message.await_args.kwargs['reply_markup'], s.chat_id)
        return
    elif flow == "subscription":
        state = await subscription_handlers.handle_manage_subscription_choice(s.update, s.context)
        assert state is State.BOOKING_MENU
        assert s.message.reply_text.await_args.kwargs['reply_markup'] == keyboards.booking_menu_keyboard()
        state = await start_handlers.handle_booking_menu_choice(s.update, s.context)
        assert state is State.CHOOSING
        assert_menu(s.context.bot.send_message.await_args.kwargs['reply_markup'], s.chat_id)
        return
    elif flow == "registration":
        state = await profile_registration_handlers._handle_name_special_inputs(
            s.update, s.context, texts.BACK_BUTTON_TEXT, s.chat_id, {c.PD_ACTION: c.ACTION_BOOKING})
    elif flow == "legacy_menu":
        state = await appointment_handlers.handle_manage_appointments_menu_choice(s.update, s.context)
    else:
        s.message.text = texts.MANAGE_APPOINTMENTS_TEXT
        state = await start_handlers.start_choice(s.update, s.context)
    assert state == State.CHOOSING
    assert_menu(s.message.reply_text.await_args.kwargs["reply_markup"], s.chat_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["sub_time:cancel", "sub_time:12:00", "cancel_to_main_menu"])
async def test_recurring_cancel_or_lost_date_restores_main_menu(scenario, data):
    s = scenario
    s.query.data = data
    s.update.message = None
    if data == "sub_time:12:00":
        s.context.user_data[c.UD_SUBSCRIPTION_DATE] = "invalid-date"
        s.context.user_data[c.UD_SUBSCRIPTION_SLOTS] = [{"time_str": "12:00"}]
    if data == "cancel_to_main_menu":
        state = await subscription_handlers.handle_sub_date_selection(s.update, s.context)
    else:
        state = await subscription_handlers.handle_sub_time_selection(s.update, s.context)
    assert state == State.CHOOSING
    assert_menu(s.context.bot.send_message.await_args.kwargs["reply_markup"], s.chat_id)


def test_retired_keyboard_and_state_are_not_emitted_by_any_handler():
    assert not hasattr(keyboards, "manage_appointments_menu_keyboard")
    handlers_dir = Path(reminder_handlers.__file__).parent
    for path in handlers_dir.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("manage_appointments_menu_keyboard", "MANAGE_APPOINTMENTS_MENU"), path


@pytest.mark.asyncio
async def test_real_reminders_back_routing_restores_main_menu_for_client_and_admin(scenario, mocker):
    mocker.patch.object(reminder_handlers, "_current_reminders", return_value=(24, None))
    s = scenario
    bot = SimpleNamespace(username="unit_test_bot", send_message=AsyncMock(),
                          answer_callback_query=AsyncMock(), edit_message_text=AsyncMock())
    app = SimpleNamespace(bot=bot)
    s.context.bot = bot
    user = {"id": s.chat_id, "is_bot": False, "first_name": "Анна"}
    conversation = build_conversation_handler()
    save = mocker.patch.object(reminder_handlers, "_update_user_reminder_hours")
    for value in (texts.SET_REMINDER_TEXT, "set_reminder:back", "set_reminder:back"):
        message = {"message_id": 1, "date": 1, "chat": {"id": s.chat_id, "type": "private"}, "from": user}
        if value.startswith("set_reminder:"):
            payload = {"update_id": 1, "callback_query": {"id": "1", "from": user, "chat_instance": "1",
                                                        "message": message, "data": value}}
        else:
            message["text"] = value
            payload = {"update_id": 1, "message": message}
        update = Update.de_json(payload, bot)
        check = conversation.check_update(update)
        assert check is not None
        await conversation.handle_update(update, app, check, s.context)
    # The first Back opens settings; the repeated old callback uses global safe recovery.
    assert conversation._conversations[(s.chat_id, s.chat_id)] == State.CHOOSING
    assert_menu(bot.send_message.await_args.kwargs["reply_markup"], s.chat_id)
    save.assert_not_called()
