"""Проверки удобства и маршрутизации главного меню."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import bot_keyboards as keyboards
from appointment_bot import texts
from appointment_bot.handlers import appointment_handlers
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.start_handlers import start_bot, start_choice
from appointment_bot.handlers.states import State


def _message_update(text: str = "/start"):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    return (
        SimpleNamespace(
            effective_chat=SimpleNamespace(id=123, type="private"),
            effective_user=SimpleNamespace(id=123),
            message=message,
            effective_message=message,
            callback_query=None,
        ),
        message,
    )


def test_main_menu_is_compact_and_persistent():
    markup = keyboards.main_menu_keyboard()
    labels = [[button.text for button in row] for row in markup.keyboard]

    assert labels == [
        [texts.BOOK_SESSION_TEXT, texts.VIEW_SESSIONS_TEXT],
        [texts.THERAPY_MENU_TEXT, texts.PROFILE_MENU_TEXT],
        [texts.CONTACT_MENU_TEXT],
    ]
    assert markup.is_persistent is True
    assert markup.one_time_keyboard is False
    assert markup.resize_keyboard is True
    assert texts.RESTART_BUTTON_TEXT not in {label for row in labels for label in row}


@pytest.mark.parametrize("existing", [False, True])
def test_regular_menu_describes_creating_changing_and_disabling_schedule(existing):
    labels = [button.text for row in keyboards.subscription_management_keyboard(existing).keyboard for button in row]
    assert labels[0] == (texts.EDIT_SUBSCRIPTION_TEXT if existing else texts.CREATE_SUBSCRIPTION_TEXT)
    assert (texts.DELETE_SUBSCRIPTION_TEXT in labels) is existing
    assert texts.LEGACY_CREATE_SUBSCRIPTION_TEXT not in labels
    assert texts.LEGACY_DELETE_SUBSCRIPTION_TEXT not in labels


def test_list_pagination_is_not_confused_with_leaving_the_section():
    options = [{"text": str(i), "callback_data": f"pick:{i}"} for i in range(21)]
    keyboard = keyboards.create_paginated_keyboard(options, page=1)
    buttons = {button.callback_data: button.text for row in keyboard.inline_keyboard for button in row}
    assert buttons["page_page:0"] == "⬅️ Предыдущие"
    assert buttons["page_page:2"] == "Следующие ➡️"
    assert buttons["cancel_to_main_menu"] == texts.CANCEL_ACTION_TEXT


@pytest.mark.asyncio
async def test_start_greets_returning_user_by_name_without_privacy_repeat():
    update, message = _message_update()
    context = SimpleNamespace(user_data={c.UD_NAME: "Анна"})

    state = await start_bot.__wrapped__(update, context)

    assert state is State.CHOOSING
    message.reply_text.assert_awaited_once()
    assert message.reply_text.await_args.args[0] == texts.MSG_WELCOME_BACK.format(
        name="Анна",
    )


@pytest.mark.asyncio
async def test_start_shows_privacy_notice_to_new_user():
    update, message = _message_update()
    context = SimpleNamespace(user_data={})

    state = await start_bot.__wrapped__(update, context)

    assert state is State.CHOOSING
    assert message.reply_text.await_args.args[0] == texts.SHORT_PRIVACY_WARNING


@pytest.mark.asyncio
async def test_ordinary_booking_button_starts_booking(mocker):
    update, _message = _message_update(texts.SINGLE_BOOKING_TEXT)
    context = SimpleNamespace(user_data={c.UD_NAME: "Анна"})
    initiate_booking = mocker.patch.object(
        appointment_handlers,
        "initiate_date_selection_for_booking",
        new_callable=AsyncMock,
        return_value=State.DATE,
    )

    state = await start_choice(update, context)

    assert state is State.DATE
    initiate_booking.assert_awaited_once_with(update, context)


@pytest.mark.asyncio
async def test_booking_root_only_shows_choices_and_clears_old_confirmation(mocker):
    update, message = _message_update(texts.BOOK_SESSION_TEXT)
    context = SimpleNamespace(user_data={c.UD_NAME: 'Анна', c.UD_BOOKING_CONFIRM_TOKEN: 'old'})
    initiate = mocker.patch.object(appointment_handlers, 'initiate_date_selection_for_booking', new_callable=AsyncMock)
    assert await start_choice(update, context) is State.BOOKING_MENU
    initiate.assert_not_awaited()
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data
    assert message.reply_text.await_args.kwargs['reply_markup'] == keyboards.booking_menu_keyboard()


def test_profile_contains_video_and_main_menu_does_not_repeat_nested_actions():
    main = {button.text for row in keyboards.main_menu_keyboard().keyboard for button in row}
    profile = {button.text for row in keyboards.info_menu_keyboard().keyboard for button in row}
    booking = {button.text for row in keyboards.booking_menu_keyboard().keyboard for button in row}
    assert texts.SESSION_LINK_TEXT in profile and texts.SESSION_LINK_TEXT not in main
    assert texts.MANAGE_SUBSCRIPTION_TEXT in booking and texts.MANAGE_SUBSCRIPTION_TEXT not in main
    assert booking == {texts.SINGLE_BOOKING_TEXT, texts.MANAGE_SUBSCRIPTION_TEXT, texts.BACK_BUTTON_TEXT}


def test_routine_instructions_stay_short_without_truncating_user_content():
    # Budgets apply to authored UI copy, not client text, dates or report rows.
    for name in (
        "SHORT_PRIVACY_WARNING", "THERAPY_PRIVACY_NOTICE", "MSG_ENTER_TG_CONTACT_OPTIONAL_PROMPT",
        "MSG_CHOOSE_DATE_PROMPT", "MSG_CALENDAR_WRITE_UNCERTAIN", "MSG_CANCEL_REASON_CUSTOM",
        "MSG_CHOOSE_REMINDER", "MSG_SESSION_REMINDERS", "MSG_ASK_REMINDER_HOURS",
        "MSG_CONFIRM_SUB_DELETE", "MSG_CONFIRM_CANCEL_ALL_APPOINTMENTS",
    ):
        assert len(getattr(texts, name).encode("utf-16-le")) // 2 <= 260, name
    assert len(texts.MSG_DELETE_CONFIRMATION) <= 520
    for fragment in ("сервере", "без отдельного шифрования", "резервных копиях", "локальные копии",
                     "Удаление не очищает старые сообщения и копии", "необязательно"):
        assert fragment in texts.THERAPY_PRIVACY_NOTICE
