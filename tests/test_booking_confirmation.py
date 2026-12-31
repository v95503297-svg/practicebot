"""Подтверждение, возврат к выбору и защита от устаревших кнопок записи."""

import asyncio
import datetime
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import ReplyKeyboardRemove
from telegram.error import BadRequest, TimedOut

from appointment_bot import bot_keyboards, texts
from appointment_bot.booking_presentation import format_booking_date
from appointment_bot.handlers import booking_handlers, common_utils, reschedule_handlers
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State


@pytest.fixture(autouse=True)
def booking_clock(monkeypatch):
    # These UI fixtures select January 2030; keep the booking horizon meaningful.
    from test_booking_lead_time import frozen_module
    now = datetime.datetime.fromisoformat("2030-01-01T12:00:00+03:00")
    monkeypatch.setattr(booking_handlers, "datetime", frozen_module(now))


def _scenario():
    slot = {
        "event_id": "a" * 1024 + "_20300110T090000Z",
        "etag": '"original-version"',
        "time_str": "12:00",
        "start_obj": {"dateTime": "2030-01-10T12:00:00+03:00"},
        "end_obj": {"dateTime": "2030-01-10T13:00:00+03:00"},
    }
    context = SimpleNamespace(
        user_data={
            c.UD_NAME: "Анна", c.UD_TELEGRAM_CONTACT: "https://t.me/anna_test",
            c.UD_SELECTED_DATE: "2030-01-10", c.UD_SLOTS: [slot],
        },
        bot=SimpleNamespace(send_message=AsyncMock()),
    )
    query = SimpleNamespace(
        data="select_time:12:00", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=123)),
    )
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=123, type="private"),
                             effective_user=SimpleNamespace(id=123))
    service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True), notify_admin_of_new_booking=AsyncMock(),
    )
    return update, context, service, slot


@pytest.mark.asyncio
@pytest.mark.parametrize("available_kind", ["gone", "changed_version", "different_event"])
async def test_confirmation_does_not_book_changed_or_expired_slot(mocker, available_kind):
    update, context, service, slot = _scenario()
    await booking_handlers.handle_time_callback(update, context)
    available = {
        "gone": [],
        "changed_version": [{**slot, "etag": '"new-version"'}],
        "different_event": [{**slot, "event_id": "new-slot-at-same-time"}],
    }[available_kind]
    mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
        return_value=available,
    )
    update.callback_query.data = f"booking_confirm:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"

    await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    service.book_appointment.assert_not_awaited()
    service.notify_admin_of_new_booking.assert_not_awaited()
    update.callback_query.edit_message_text.assert_awaited_with(texts.MSG_SLOT_NO_LONGER_AVAILABLE)
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data


@pytest.mark.asyncio
async def test_cancel_confirmation_does_not_touch_calendar(mocker):
    update, context, service, _ = _scenario()
    calendar = mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
    )
    await booking_handlers.handle_time_callback(update, context)
    update.callback_query.data = f"booking_cancel:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"

    state = await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    assert state is State.CHOOSING
    service.book_appointment.assert_not_awaited()
    calendar.assert_not_awaited()
    update.callback_query.edit_message_text.assert_awaited_with(texts.MSG_BOOKING_NOT_CREATED)
    assert set(context.user_data) == {c.UD_NAME, c.UD_TELEGRAM_CONTACT}


@pytest.mark.asyncio
async def test_change_time_refreshes_availability_and_invalidates_old_confirmation(mocker):
    update, context, service, slot = _scenario()
    new_slot = {**slot, "time_str": "15:00", "event_id": "afternoon-slot"}
    calendar = mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
        return_value=[new_slot],
    )
    await booking_handlers.handle_time_callback(update, context)
    old_token = context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]
    update.callback_query.data = f"booking_time:{old_token}"

    state = await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    assert state is State.TIME
    calendar.assert_awaited_once_with("2030-01-10")
    assert context.user_data[c.UD_SLOTS] == [new_slot]
    assert c.UD_BOOKING_SLOT not in context.user_data
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data
    update.callback_query.data = "select_time:15:00"
    await booking_handlers.handle_time_callback(update, context)
    assert context.user_data[c.UD_BOOKING_SLOT] == new_slot
    assert context.user_data[c.UD_BOOKING_CONFIRM_TOKEN] != old_token

    update.callback_query.data = f"booking_confirm:{old_token}"
    state = await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    assert state is State.CHOOSING
    service.book_appointment.assert_not_awaited()
    update.callback_query.edit_message_text.assert_awaited_with(texts.MSG_BOOKING_CONFIRM_EXPIRED)


@pytest.mark.asyncio
@pytest.mark.parametrize("from_confirmation", [True, False])
async def test_back_to_dates_refreshes_list_without_booking(mocker, from_confirmation):
    update, context, service, slot = _scenario()
    days = [f"2030-01-{day:02}" for day in range(1, 18) if day != 10]
    calendar = mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots_for_date_range",
        new_callable=AsyncMock, return_value={day: [slot] for day in days},
    )
    if from_confirmation:
        await booking_handlers.handle_time_callback(update, context)
        update.callback_query.data = f"booking_date:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"
        state = await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)
    else:
        update.callback_query.data = "booking_back_dates"
        state = await booking_handlers.handle_time_callback(update, context)

    assert state is State.DATE
    calendar.assert_awaited_once()
    service.book_appointment.assert_not_awaited()
    assert context.user_data[c.UD_AVAILABLE_DATES] == days
    rows = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].callback_data == "select_date:2030-01-09"
    assert rows[0][1].callback_data == "select_date:2030-01-11"
    assert c.UD_SELECTED_DATE not in context.user_data
    assert c.UD_SLOTS not in context.user_data
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data


@pytest.mark.asyncio
async def test_main_menu_reset_invalidates_confirmation(mocker):
    update, context, service, _ = _scenario()
    await booking_handlers.handle_time_callback(update, context)
    update.callback_query.data = f"booking_confirm:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"
    common_utils.clear_user_conversation_data(context)
    calendar = mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
    )

    await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    service.book_appointment.assert_not_awaited()
    calendar.assert_not_awaited()


def test_date_pages_cover_all_dates_and_callbacks_fit_telegram_limit():
    first_date = datetime.date(2030, 1, 1)
    dates = [(first_date + datetime.timedelta(days=n)).isoformat() for n in range(19)]
    rendered_dates = []
    for page in range(3):
        keyboard = bot_keyboards.create_date_inline_keyboard(dates, page=page)
        for row in keyboard.inline_keyboard:
            for button in row:
                assert 1 <= len(button.callback_data.encode("utf-8")) <= 64
                if button.callback_data.startswith("select_date:"):
                    rendered_dates.append(button.callback_data.split(":", 1)[1])
    assert rendered_dates == dates
    assert format_booking_date("2030-01-01", today=datetime.date(2029, 12, 31)) == "Завтра · 1 января 2030"
    assert format_booking_date("2030-01-01", today=first_date) == "Сегодня · 1 января"


@pytest.mark.asyncio
async def test_long_event_id_never_enters_confirmation_callback():
    update, context, _, slot = _scenario()
    await booking_handlers.handle_time_callback(update, context)
    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    for row in keyboard.inline_keyboard:
        for button in row:
            assert 1 <= len(button.callback_data.encode("utf-8")) <= 64
            assert slot["event_id"] not in button.callback_data


@pytest.mark.asyncio
async def test_telegram_edit_failure_after_booking_delivers_success_without_retry(mocker):
    update, context, service, slot = _scenario()
    mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
        return_value=[slot],
    )
    await booking_handlers.handle_time_callback(update, context)
    update.callback_query.data = f"booking_confirm:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"
    update.callback_query.edit_message_text.side_effect = [None, BadRequest("Message can't be edited")]

    state = await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    assert state is State.CHOOSING
    service.book_appointment.assert_awaited_once()
    assert context.bot.send_message.await_args.args[1].startswith("✅ Вы записаны!")
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data


@pytest.mark.asyncio
async def test_calendar_unavailable_before_confirmation_leaves_no_booking(mocker):
    update, context, service, _ = _scenario()
    mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
        side_effect=booking_handlers.gc_services.CalendarServiceError("Calendar unavailable"),
    )
    await booking_handlers.handle_time_callback(update, context)
    update.callback_query.data = f"booking_confirm:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"

    await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)

    service.book_appointment.assert_not_awaited()
    update.callback_query.edit_message_text.assert_awaited_with(texts.MSG_CALENDAR_UNAVAILABLE)
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [BadRequest, TimedOut])
@pytest.mark.parametrize("failure_point", ["answer", "progress"])
async def test_booking_survives_telegram_transport_failure_once(mocker, caplog, error_type, failure_point):
    update, context, service, slot = _scenario()
    calendar = mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
        return_value=[slot],
    )
    await booking_handlers.handle_time_callback(update, context)
    query = update.callback_query
    query.data = f"booking_confirm:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"

    async def answer(*args, **kwargs):
        assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data
        if failure_point == "answer":
            raise error_type("private Telegram request details")

    query.answer.side_effect = answer
    if failure_point == "progress":
        query.edit_message_text.side_effect = [error_type("private Telegram request details"), None]

    assert await booking_handlers.handle_booking_confirmation(
        update, context, booking_service=service,
    ) is State.CHOOSING
    service.book_appointment.assert_awaited_once_with(
        123, "Анна", "https://t.me/anna_test", slot,
    )
    calendar.assert_awaited_once_with("2030-01-10")
    service.notify_admin_of_new_booking.assert_awaited_once()
    assert "private Telegram request details" not in caplog.text
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data

    query.edit_message_text.side_effect = None
    assert await booking_handlers.handle_booking_confirmation(
        update, context, booking_service=service,
    ) is State.CHOOSING
    service.book_appointment.assert_awaited_once()
    calendar.assert_awaited_once()


def _reschedule_confirmation():
    update, context, _, slot = _scenario()
    update.effective_user = update.effective_chat
    source = {
        "id": "original", "etag": '"source-version"',
        "start": {"dateTime": "2030-01-09T12:00:00+03:00"},
        "end": {"dateTime": "2030-01-09T13:00:00+03:00"},
        "extendedProperties": {"private": {"telegram_chat_id": "123", "booking_origin": "manual"}},
    }
    context.user_data[c.UD_RESCHEDULE] = {
        "token": "move-confirmation", "expires": time.monotonic() + 60,
        "stage": "confirm", "actions": {"confirm": None}, "source": source, "slot": slot,
    }
    service = SimpleNamespace(reschedule_appointment=AsyncMock(
        return_value=SimpleNamespace(status="success", message="Встреча перенесена."),
    ))
    context.bot_data = {"scheduler_service": service}
    update.callback_query.data = "move:confirm:move-confirmation"
    return update, context, service, source, slot


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [BadRequest, TimedOut])
@pytest.mark.parametrize("failure_point", ["answer", "progress"])
async def test_reschedule_survives_telegram_transport_failure_once(mocker, caplog, error_type, failure_point):
    update, context, service, source, slot = _reschedule_confirmation()
    notify = mocker.patch.object(reschedule_handlers, "notify_reschedule", new_callable=AsyncMock)
    query = update.callback_query

    async def answer(*args, **kwargs):
        assert "token" not in context.user_data.get(c.UD_RESCHEDULE, {})
        if failure_point == "answer":
            raise error_type("private Telegram request details")

    query.answer.side_effect = answer
    if failure_point == "progress":
        query.edit_message_text.side_effect = [error_type("private Telegram request details"), None]

    assert await reschedule_handlers.handle_reschedule(update, context) is State.CHOOSING
    service.reschedule_appointment.assert_awaited_once_with(123, source, slot)
    notify.assert_awaited_once()
    assert "private Telegram request details" not in caplog.text
    assert c.UD_RESCHEDULE not in context.user_data

    query.edit_message_text.side_effect = None
    assert await reschedule_handlers.handle_reschedule(update, context) is State.CHOOSING
    service.reschedule_appointment.assert_awaited_once()
    notify.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["booking", "reschedule"])
@pytest.mark.parametrize("error_type", [BadRequest, TimedOut])
async def test_invalid_confirmation_never_acts_when_acknowledgement_fails(mocker, kind, error_type):
    calendar = mocker.patch.object(booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock)
    if kind == "booking":
        update, context, service, _ = _scenario()
        await booking_handlers.handle_time_callback(update, context)
        update.callback_query.data = "booking_confirm:wrong-token"
        operation = service.book_appointment
    else:
        update, context, service, _, _ = _reschedule_confirmation()
        update.callback_query.data = "move:confirm:wrong-token"
        operation = service.reschedule_appointment
    update.callback_query.answer.side_effect = error_type("Query is too old")

    if kind == "booking":
        state = await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)
    else:
        state = await reschedule_handlers.handle_reschedule(update, context)

    assert state is State.CHOOSING
    operation.assert_not_awaited()
    calendar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), RuntimeError("programming error")])
async def test_callback_acknowledgement_does_not_suppress_non_telegram_errors(error):
    query = SimpleNamespace(answer=AsyncMock(side_effect=error))
    with pytest.raises(type(error)):
        await common_utils.answer_callback_safely(query)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["booking", "reschedule"])
async def test_duplicate_confirmation_during_slow_acknowledgement_cannot_repeat_operation(mocker, kind):
    if kind == "booking":
        update, context, service, slot = _scenario()
        await booking_handlers.handle_time_callback(update, context)
        update.callback_query.data = f"booking_confirm:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"
        mocker.patch.object(
            booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock, return_value=[slot],
        )
        operation = service.book_appointment

        async def confirm():
            return await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)
    else:
        update, context, service, _, _ = _reschedule_confirmation()
        mocker.patch.object(reschedule_handlers, "notify_reschedule", new_callable=AsyncMock)
        operation = service.reschedule_appointment

        async def confirm():
            return await reschedule_handlers.handle_reschedule(update, context)

    acknowledgement_started, finish_acknowledgement = asyncio.Event(), asyncio.Event()

    async def answer(*args, **kwargs):
        if kwargs.get("show_alert"):  # Expired duplicate callback can finish while the first ACK waits.
            return
        acknowledgement_started.set()
        await finish_acknowledgement.wait()
        raise TimedOut()

    update.callback_query.answer.side_effect = answer
    first_confirmation = asyncio.create_task(confirm())
    try:
        await asyncio.wait_for(acknowledgement_started.wait(), timeout=2)
        assert await asyncio.wait_for(confirm(), timeout=2) is State.CHOOSING
        operation.assert_not_awaited()
    finally:
        finish_acknowledgement.set()
        assert await asyncio.wait_for(first_confirmation, timeout=2) is State.CHOOSING
    operation.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_result", [False, True, "calendar_error"])
async def test_booking_loading_message_precedes_first_calendar_request(mocker, limit_result):
    update, context, service, slot = _scenario()
    update.message = None
    message = update.callback_query.message
    message.reply_text = AsyncMock()
    context.user_data[c.UD_BOOKING_CONFIRM_TOKEN] = "previous-confirmation"
    context.user_data[c.UD_BOOKING_SLOT] = slot

    async def check_limit(chat_id):
        message.reply_text.assert_awaited_once()
        assert message.reply_text.await_args.args == (texts.MSG_SEARCHING_DATES,)
        assert isinstance(message.reply_text.await_args.kwargs["reply_markup"], ReplyKeyboardRemove)
        assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data
        assert c.UD_BOOKING_SLOT not in context.user_data
        if limit_result == "calendar_error":
            raise booking_handlers.gc_services.CalendarServiceError("unavailable")
        return limit_result

    service.check_booking_limit = AsyncMock(side_effect=check_limit)
    dates = mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots_for_date_range", new_callable=AsyncMock,
        return_value={"2030-01-10": [slot]},
    )

    state = await booking_handlers.initiate_date_selection_for_booking(update, context, booking_service=service)

    service.check_booking_limit.assert_awaited_once_with(123)
    assert [call.args[0] for call in message.reply_text.await_args_list].count(texts.MSG_SEARCHING_DATES) == 1
    edited = message.reply_text.return_value.edit_text
    edited.assert_awaited_once()
    if limit_result is False:
        assert state is State.DATE
        message.reply_text.assert_awaited_once()
        assert texts.MSG_CHOOSE_DATE_PROMPT in edited.await_args.args[0]
        assert edited.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "select_date:2030-01-10"
        dates.assert_awaited_once()
    else:
        assert state is State.CHOOSING
        dates.assert_not_awaited()
        expected = (texts.MSG_CALENDAR_UNAVAILABLE if limit_result == "calendar_error"
                    else texts.MSG_BOOKING_LIMIT_REACHED.format(limit=booking_handlers.MAX_ACTIVE_BOOKINGS))
        assert edited.await_args.args[0] == expected
        assert message.reply_text.await_args.kwargs["reply_markup"] == bot_keyboards.main_menu_keyboard(123)


@pytest.mark.asyncio
async def test_booking_loading_waits_for_a_name_but_not_a_username(mocker):
    update, context, service, _ = _scenario()
    update.message = None
    message = update.callback_query.message
    message.reply_text = AsyncMock()
    context.user_data.pop(c.UD_NAME)
    mocker.patch.object(common_utils, "ensure_user_data_loaded", new_callable=AsyncMock)
    service.check_booking_limit = AsyncMock()
    dates = mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots_for_date_range", new_callable=AsyncMock,
    )

    state = await booking_handlers.initiate_date_selection_for_booking(update, context, booking_service=service)

    assert state is State.NAME
    assert all(call.args[0] != texts.MSG_SEARCHING_DATES for call in message.reply_text.await_args_list)
    service.check_booking_limit.assert_not_awaited()
    dates.assert_not_awaited()

@pytest.mark.asyncio
async def test_deleted_loading_message_replies_with_picker_without_second_lookup(mocker):
    update, context, service, slot = _scenario()
    update.message = SimpleNamespace(reply_text=AsyncMock())
    update.message.reply_text.return_value.edit_text.side_effect = BadRequest("Message to edit not found")
    service.check_booking_limit = AsyncMock(return_value=False)
    search = mocker.patch.object(booking_handlers.gc_services, "get_free_slots_for_date_range",
                                 new_callable=AsyncMock, return_value={"2030-01-10": [slot]})
    assert await booking_handlers.initiate_date_selection_for_booking(update, context, booking_service=service) is State.DATE
    assert update.message.reply_text.await_count == 2
    picker = update.message.reply_text.await_args.kwargs["reply_markup"]
    assert picker.inline_keyboard[0][0].callback_data == "select_date:2030-01-10"
    search.assert_awaited_once()
    service.check_booking_limit.assert_awaited_once_with(123)


@pytest.mark.asyncio
async def test_new_year_short_date_keeps_lead_time_and_horizon(mocker, monkeypatch):
    from test_booking_lead_time import frozen_module
    monkeypatch.setattr(booking_handlers, "datetime", frozen_module(
        datetime.datetime.fromisoformat("2029-12-28T12:00:00+03:00")))
    update, context, _, slot = _scenario()
    update.message = SimpleNamespace(reply_text=AsyncMock())
    search = mocker.patch.object(booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
                                 return_value=[slot])
    for invalid in ("31.02", "27.12", "10.01.2029", "31.01.2030"):
        update.message.text = invalid
        assert await booking_handlers.handle_manual_date_input(update, context) is State.DATE
    search.assert_not_awaited()
    update.message.text = "10.01"
    assert await booking_handlers.handle_manual_date_input(update, context) is State.TIME
    search.assert_awaited_once_with("2030-01-10")


@pytest.mark.asyncio
async def test_expired_day_is_removed_without_moving_to_first_page(mocker):
    update, context, _, _ = _scenario()
    days = [f"2030-01-{day:02}" for day in range(1, 12)]
    context.user_data[c.UD_AVAILABLE_DATES] = days
    update.callback_query.data = "select_date:2030-01-10"
    mocker.patch.object(booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock, return_value=[])
    assert await booking_handlers.handle_date_callback(update, context) is State.DATE
    rows = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert [button.callback_data for button in rows[0]] == ["select_date:2030-01-09", "select_date:2030-01-11"]
    assert "2030-01-10" not in context.user_data[c.UD_AVAILABLE_DATES]
