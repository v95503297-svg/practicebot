"""Список записей, навигация и переход к существующей безопасной отмене."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import bot_keyboards, google_calendar_services as calendar, texts
from appointment_bot.booking_presentation import format_appointments_page
from appointment_bot.handlers import appointment_handlers, cancellation_handlers
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State


def _appointment(event_id="long-id_20301001T090000Z", start="2030-10-01T12:00:00+03:00", origin="manual"):
    return {
        "text": "01-10-2030 в 12:00", "callback_data": f"select_cancel:{event_id}",
        "start_iso": start, "booking_origin": origin,
        "etag": '"version-1"',
    }


def _scenario():
    message = SimpleNamespace(text=texts.VIEW_SESSIONS_TEXT, reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=123, type="private"), effective_user=SimpleNamespace(id=123),
        message=message, callback_query=None,
    )
    context = SimpleNamespace(user_data={c.UD_NAME: "Анна"}, bot=SimpleNamespace(send_message=AsyncMock()))
    return update, context


@pytest.mark.parametrize('count', [1, 2, 6])
def test_legacy_cancellation_picker_also_offers_cancel_all_only_for_multiple_meetings(count):
    records = [_appointment(event_id=f'legacy-{index}') for index in range(count)]
    markup = bot_keyboards.create_cancel_inline_keyboard(records, action_token='deadbeef')
    callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert ('cancel_all:request' in callbacks) is (count > 1)
    assert 'select_cancel:deadbeef:legacy-0' in callbacks


def _click(update, data):
    query = SimpleNamespace(
        data=data, message=SimpleNamespace(chat=SimpleNamespace(id=123), reply_text=AsyncMock()),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    update.message = None
    update.callback_query = query
    return query


def test_cards_are_chronological_across_month_boundary_and_show_origin():
    october = _appointment()
    september = _appointment("earlier", "2030-09-30T18:00:00+03:00", "recurring")
    text = format_appointments_page([october, september])

    assert text.index("30 сентября") < text.index("1 октября")
    assert "🔄 Пн, 30 сентября 2030 · 18:00" in text
    assert text.count("встреча из регулярного расписания") == 1
    assert "Время московское" in text


def test_list_with_cards_does_not_repeat_dates_above_their_buttons():
    appointment = dict(_appointment(), card_ref="card1")
    text = format_appointments_page([appointment])
    assert "На ближайший 31 день: 1" in text
    assert "Выберите встречу" in text
    assert "1 октября" not in text
    assert "12:00" not in text
    assert "без карточки" not in text
    assert "Время московское" in text


def test_mixed_list_keeps_missing_card_visible_without_repeating_normal_meeting():
    appointments = [dict(_appointment(), card_ref="card1"),
                    _appointment("legacy", "2030-10-02T18:00:00+03:00", "recurring")]
    text = format_appointments_page(appointments)
    assert "1 октября" not in text
    assert "🔄 Ср, 2 октября 2030 · 18:00" in text
    assert "кнопки отмены и переноса" in text


def test_second_page_does_not_repeat_first_page_or_its_recurring_legend():
    appointments = [dict(_appointment(str(index), f"2030-10-0{index + 1}T12:00:00+03:00", "recurring"),
                         card_ref=f"card{index}") for index in range(5)]
    appointments.append(_appointment("legacy", "2030-10-06T12:00:00+03:00"))
    text = format_appointments_page(appointments, page=1)
    assert "6 октября" in text
    assert "1 октября" not in text
    assert "регулярного" not in text
    assert "Страница 2 из 2" in text


def _callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


@pytest.mark.parametrize("count", [0, 1, 2, 6])
def test_normal_list_opens_cards_without_duplicate_actions_or_refresh(count):
    appointments = [dict(_appointment(str(index)), card_ref=f"card{index}") for index in range(count)]
    callbacks = _callbacks(bot_keyboards.my_appointments_keyboard(count, "token", appointments=appointments))

    assert sum(value.startswith("appointment:open:") for value in callbacks) == min(count, 5)
    assert "my_appointments:cancel:token" not in callbacks
    assert "my_appointments:reschedule:token" not in callbacks
    assert "my_appointments:refresh:token" not in callbacks
    assert ("my_appointments:cancel_all:token" in callbacks) is (count > 1)
    assert "waitlist:open" in callbacks
    assert "my_appointments:menu:token" in callbacks


def test_legacy_meeting_without_card_keeps_safe_actions_only_on_its_page():
    appointments = [dict(_appointment(str(index)), card_ref=f"card{index}") for index in range(5)]
    appointments.append(_appointment("legacy", "2030-10-02T12:00:00+03:00"))

    first = _callbacks(bot_keyboards.my_appointments_keyboard(6, "token", appointments=appointments))
    last = _callbacks(bot_keyboards.my_appointments_keyboard(6, "token", page=1, appointments=appointments))

    assert "my_appointments:cancel:token" not in first
    assert "my_appointments:reschedule:token" not in first
    assert "my_appointments:page_1:token" in first
    assert "my_appointments:cancel:token" in last
    assert "my_appointments:reschedule:token" in last
    assert "my_appointments:page_0:token" in last
    assert not any("refresh" in value for value in last)


def test_legacy_keyboard_caller_without_records_does_not_lose_actions():
    callbacks = _callbacks(bot_keyboards.my_appointments_keyboard(1, "token"))
    assert "my_appointments:cancel:token" in callbacks
    assert "my_appointments:reschedule:token" in callbacks
    assert "my_appointments:cancel_all:token" not in callbacks


@pytest.mark.asyncio
async def test_view_to_cancel_uses_existing_ownership_protected_flow(mocker):
    update, context = _scenario()
    event_id = "a" * 1024 + "_20301001T090000Z"
    load = mocker.patch.object(calendar, "get_user_appointments", new_callable=AsyncMock,
                               return_value=([_appointment(event_id)], {event_id: "01-10-2030 в 12:00"}))
    assert await appointment_handlers.handle_check_sessions(update, context) is State.VIEWING_APPOINTMENTS
    menu = update.message.reply_text.await_args.kwargs["reply_markup"]
    query = _click(update, menu.inline_keyboard[0][0].callback_data)

    state = await appointment_handlers.handle_my_appointments_action(update, context)

    assert state is State.CANCEL_DATE
    assert all(call.args == (123,) for call in load.await_args_list)
    cancel_menu = query.edit_message_text.await_args.kwargs["reply_markup"]
    query.data = cancel_menu.inline_keyboard[0][0].callback_data
    assert len(query.data.encode("utf-8")) <= 64
    service = SimpleNamespace(cancel_appointment=AsyncMock(return_value=True), notify_admin_of_cancellation=AsyncMock())
    await cancellation_handlers.handle_cancel_callback(update, context, booking_service=service)
    service.cancel_appointment.assert_not_awaited()
    query.data = f"cancel_one:confirm:{context.user_data[c.UD_CANCEL_CONFIRM_TOKEN]}"
    await cancellation_handlers.handle_cancel_callback(update, context, booking_service=service)
    service.cancel_appointment.assert_awaited_once_with(event_id, 123, expected_etag='"version-1"')


@pytest.mark.asyncio
async def test_cancel_all_from_cards_requires_explicit_confirmation(mocker):
    update, context = _scenario()
    mocker.patch.object(calendar, "get_user_appointments", new_callable=AsyncMock,
                       return_value=([_appointment()], {"long-id_20301001T090000Z": "01-10-2030 в 12:00"}))
    disable = mocker.patch.object(cancellation_handlers, "_disable_recurring_booking", new_callable=AsyncMock)
    await appointment_handlers.handle_check_sessions(update, context)
    token = context.user_data[c.UD_APPOINTMENTS_MENU_TOKEN]
    query = _click(update, f"my_appointments:cancel_all:{token}")

    state = await appointment_handlers.handle_my_appointments_action(update, context)

    assert state is State.CANCEL_DATE
    preview = query.edit_message_text.await_args.args[0]
    assert preview.startswith(texts.MSG_CONFIRM_CANCEL_ALL_APPOINTMENTS.format(count=1))
    assert texts.MSG_CANCEL_CONFIRM_NOTICE in preview
    assert c.UD_CANCEL_ALL_TOKEN in context.user_data
    disable.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_empty_list_removes_cancel_actions_and_invalidates_old_menu(mocker):
    update, context = _scenario()
    load = mocker.patch.object(calendar, "get_user_appointments", new_callable=AsyncMock,
                              side_effect=[([_appointment()], {}), ([], {})])
    await appointment_handlers.handle_check_sessions(update, context)
    old_token = context.user_data[c.UD_APPOINTMENTS_MENU_TOKEN]
    query = _click(update, f"my_appointments:refresh:{old_token}")
    state = await appointment_handlers.handle_my_appointments_action(update, context)

    assert state is State.VIEWING_APPOINTMENTS
    assert "записей пока нет" in query.edit_message_text.await_args.args[0]
    buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert not any("cancel" in button.callback_data for row in buttons for button in row)
    assert context.user_data[c.UD_APPOINTMENTS_MENU_TOKEN] != old_token
    query.data = f"my_appointments:cancel_all:{old_token}"
    await appointment_handlers.handle_my_appointments_action(update, context)
    assert load.await_count == 2
    query.edit_message_text.assert_awaited_with(texts.MSG_APPOINTMENTS_MENU_EXPIRED)


@pytest.mark.asyncio
async def test_calendar_error_restores_menu_without_claiming_empty_list(mocker):
    update, context = _scenario()
    mocker.patch.object(calendar, "get_user_appointments", new_callable=AsyncMock,
                       side_effect=calendar.CalendarServiceError("Unavailable"))
    state = await appointment_handlers.handle_check_sessions(update, context)
    assert state is State.CHOOSING
    assert update.message.reply_text.await_args.args[0] == texts.MSG_CALENDAR_UNAVAILABLE


@pytest.mark.asyncio
async def test_refreshed_cancellation_indices_cannot_reuse_old_token(mocker):
    update, context = _scenario()
    context.user_data.update({
        c.UD_CANCELLATION_DETAILS: {"0": {"event_id": "old", "details": "30-09-2030 в 12:00"}},
        c.UD_APPOINTMENT_CANCEL_TOKEN: "deadbeef",
    })
    mocker.patch.object(calendar, "get_user_appointments", new_callable=AsyncMock,
                       return_value=([_appointment("new")], {"new": "01-10-2030 в 12:00"}))
    query = _click(update, "cancel_page:0")
    service = SimpleNamespace(cancel_appointment=AsyncMock(), notify_admin_of_cancellation=AsyncMock())
    await cancellation_handlers.handle_cancel_callback(update, context, booking_service=service)
    assert context.user_data[c.UD_APPOINTMENT_CANCEL_TOKEN] != "deadbeef"
    query.data = "select_cancel:deadbeef:0"
    await cancellation_handlers.handle_cancel_callback(update, context, booking_service=service)
    service.cancel_appointment.assert_not_awaited()


@pytest.mark.asyncio
async def test_calendar_adapter_provides_card_date_and_origin(mocker):
    mocker.patch.object(calendar, "get_raw_user_appointments", new_callable=AsyncMock, return_value=[{
        "id": "event", "start": {"dateTime": "2030-10-01T09:00:00+00:00"},
        "etag": '"version-1"',
        "extendedProperties": {"private": {"booking_origin": "recurring"}},
    }])
    options, _ = await calendar.get_user_appointments(123)
    assert options[0]["start_iso"] == "2030-10-01T12:00:00+03:00"
    assert options[0]["booking_origin"] == "recurring"
    assert options[0]["etag"] == '"version-1"'
