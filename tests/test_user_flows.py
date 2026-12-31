"""Интеграционные тесты основных пользовательских диалогов."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from appointment_bot import google_calendar_services as gc_services
from appointment_bot import texts
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.booking_presentation import format_booking_date
from appointment_bot.database import (
    Client,
    ClientRepository,
    Database,
    RecurringBookingRepository,
)
from appointment_bot.handlers import booking_handlers, cancellation_handlers
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.profile_deletion_handlers import handle_delete_confirmation
from appointment_bot.handlers.profile_registration_handlers import (
    handle_name,
    handle_tg_username_input,
)
from appointment_bot.handlers.states import State
from appointment_bot.services import (
    AppointmentOwnershipError,
    BookingLimitReachedError,
    BulkCancellationResult,
)


def _make_database(tmp_path) -> Database:
    database_path = tmp_path / "user-flows.sqlite3"
    db = Database(f"sqlite:///{database_path.as_posix()}")
    db.migrate()
    return db


def _make_context(user_data=None, db: Database | None = None):
    bot_data = {}
    if db is not None:
        bot_data["di_container"] = SimpleNamespace(db=Mock(return_value=db))
    return SimpleNamespace(
        user_data={} if user_data is None else user_data,
        bot_data=bot_data,
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def _make_message_update(chat_id: int, text: str, username: str | None = None):
    message = SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(username=username),
        reply_text=AsyncMock(),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type="private"),
        effective_user=SimpleNamespace(id=chat_id, username=username),
        message=message,
        effective_message=message,
        callback_query=None,
    )
    return update, message


def _make_callback_update(chat_id: int, data: str):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        reply_text=AsyncMock(),
    )
    query = SimpleNamespace(
        data=data,
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type="private"),
        effective_user=SimpleNamespace(id=chat_id),
        message=None,
        effective_message=message,
        callback_query=query,
    )
    return update, query


def _get_client(db: Database, chat_id: int) -> Client | None:
    session = db.get_session()
    try:
        return ClientRepository(session).get_by_id(chat_id)
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("username", [None, "anna_test"])
async def test_registration_saves_name_and_optional_telegram_contact_without_a_question(tmp_path, username):
    db = _make_database(tmp_path)
    chat_id = 501
    context = _make_context(db=db)
    update, message = _make_message_update(chat_id, "Анна", username=username)

    state = await handle_name(update, context, db=db)

    assert state is State.CHOOSING
    assert context.user_data[c.UD_NAME] == "Анна"
    assert c.UD_PENDING_DETAILS not in context.user_data
    client = _get_client(db, chat_id)
    assert client is not None
    assert client.name == "Анна"
    assert client.telegram_contact == ("https://t.me/anna_test" if username else None)

    # Explicit contact editing remains available, but isn't an onboarding gate.
    context.user_data[c.UD_PENDING_DETAILS] = {c.PD_ACTION: c.ACTION_GO_TO_MAIN_MENU}
    message.text = "@anna_test"
    state = await handle_tg_username_input(update, context, db=db)

    assert state is State.CHOOSING
    assert context.user_data[c.UD_TELEGRAM_CONTACT] == "https://t.me/anna_test"
    assert c.UD_PENDING_DETAILS not in context.user_data
    client = _get_client(db, chat_id)
    assert client is not None
    assert client.telegram_contact == "https://t.me/anna_test"
    assert texts.MSG_NAME_THANKS_SAVED.format(name="Анна") in {
        call.args[0] for call in message.reply_text.await_args_list
    }


@pytest.mark.asyncio
async def test_booking_flow_selects_date_and_books_slot(mocker):
    chat_id = 502
    selected_date = (datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=1)).isoformat()
    slot = {
        "time_str": "12:00",
        "event_id": "slot-1",
        "etag": "\"slot-version\"",
        "start_obj": {"dateTime": f"{selected_date}T12:00:00+03:00"},
        "end_obj": {"dateTime": f"{selected_date}T13:00:00+03:00"},
    }
    mocker.patch.object(
        booking_handlers.gc_services,
        "get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={selected_date: [slot]},
    )
    mocker.patch.object(
        booking_handlers.gc_services,
        "get_free_slots",
        new_callable=AsyncMock,
        return_value=[slot],
    )
    booking_service = SimpleNamespace(
        check_booking_limit=AsyncMock(return_value=False),
        book_appointment=AsyncMock(return_value=True),
        notify_admin_of_new_booking=AsyncMock(),
    )
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_TELEGRAM_CONTACT: "https://t.me/anna_test",
    })
    update, _ = _make_message_update(chat_id, texts.BOOK_SESSION_TEXT)

    state = await booking_handlers.initiate_date_selection_for_booking(
        update,
        context,
        booking_service=booking_service,
    )

    assert state is State.DATE
    assert context.user_data[c.UD_AVAILABLE_DATES] == [selected_date]

    callback_update, query = _make_callback_update(
        chat_id,
        f"select_date:{selected_date}",
    )
    state = await booking_handlers.handle_date_callback(callback_update, context)

    assert state is State.TIME
    assert context.user_data[c.UD_SELECTED_DATE] == selected_date
    assert context.user_data[c.UD_SLOTS] == [slot]

    query.data = "select_time:12:00"
    state = await booking_handlers.handle_time_callback(
        callback_update,
        context,
    )

    assert state is State.CONFIRMING_BOOKING
    booking_service.book_appointment.assert_not_awaited()
    assert context.user_data[c.UD_BOOKING_SLOT] == slot
    confirmation = query.edit_message_text.await_args.kwargs["reply_markup"]
    query.data = confirmation.inline_keyboard[0][0].callback_data
    assert len(query.data.encode("utf-8")) <= 64
    state = await booking_handlers.handle_booking_confirmation(
        callback_update, context, booking_service=booking_service,
    )

    assert state is State.CHOOSING
    booking_service.book_appointment.assert_awaited_once_with(
        chat_id,
        "Анна",
        "https://t.me/anna_test",
        slot,
    )
    booking_service.notify_admin_of_new_booking.assert_awaited_once_with(
        context.bot,
        chat_id,
        "Анна",
        "https://t.me/anna_test",
        slot,
    )
    query.edit_message_text.assert_any_await(
        texts.MSG_BOOKING_SUCCESS.format(
            date=format_booking_date(selected_date, relative=False),
            time="12:00",
        ),
    )
    assert c.UD_SELECTED_DATE not in context.user_data
    assert c.UD_SLOTS not in context.user_data
    assert c.UD_AVAILABLE_DATES not in context.user_data
    assert c.UD_BOOKING_SLOT not in context.user_data
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data

    # Повторное подтверждение не создаёт вторую запись, даже если callback уже в очереди.
    await booking_handlers.handle_booking_confirmation(
        callback_update, context, booking_service=booking_service,
    )
    assert booking_service.book_appointment.await_count == 1


@pytest.mark.asyncio
async def test_booking_conflict_returns_to_main_menu(mocker):
    from test_booking_lead_time import frozen_module
    import datetime as dt
    mocker.patch.object(booking_handlers, "datetime", frozen_module(dt.datetime.fromisoformat("2030-01-01T12:00:00+03:00")))
    chat_id = 503
    slot = {
        "time_str": "14:00",
        "event_id": "stale-slot",
        "etag": "\"old-version\"",
        "start_obj": {"dateTime": "2030-01-10T14:00:00+03:00"},
        "end_obj": {"dateTime": "2030-01-10T15:00:00+03:00"},
    }
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_TELEGRAM_CONTACT: "https://t.me/anna_test",
        c.UD_SELECTED_DATE: "2030-01-10",
        c.UD_SLOTS: [slot],
    })
    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(
            side_effect=gc_services.CalendarConflictError("slot changed")
        ),
        notify_admin_of_new_booking=AsyncMock(),
    )
    mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
        return_value=[slot],
    )
    update, query = _make_callback_update(chat_id, "select_time:14:00")
    await booking_handlers.handle_time_callback(update, context)
    query.data = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    state = await booking_handlers.handle_booking_confirmation(
        update,
        context,
        booking_service=booking_service,
    )

    assert state is State.CHOOSING
    query.edit_message_text.assert_awaited_with(texts.MSG_SLOT_NO_LONGER_AVAILABLE)
    booking_service.notify_admin_of_new_booking.assert_not_awaited()
    assert c.UD_SELECTED_DATE not in context.user_data
    assert c.UD_SLOTS not in context.user_data


@pytest.mark.asyncio
async def test_booking_limit_is_reported_when_reached_during_confirmation(mocker):
    from test_booking_lead_time import frozen_module
    import datetime as dt
    mocker.patch.object(booking_handlers, "datetime", frozen_module(dt.datetime.fromisoformat("2030-01-01T12:00:00+03:00")))
    chat_id = 509
    slot = {
        "time_str": "14:00",
        "event_id": "slot-after-limit",
        "etag": '"slot-version"',
        "start_obj": {"dateTime": "2030-01-10T14:00:00+03:00"},
        "end_obj": {"dateTime": "2030-01-10T15:00:00+03:00"},
    }
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_SELECTED_DATE: "2030-01-10",
        c.UD_SLOTS: [slot],
    })
    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(
            side_effect=BookingLimitReachedError("limit reached")
        ),
        notify_admin_of_new_booking=AsyncMock(),
    )
    mocker.patch.object(
        booking_handlers.gc_services, "get_free_slots", new_callable=AsyncMock,
        return_value=[slot],
    )
    update, query = _make_callback_update(chat_id, "select_time:14:00")
    await booking_handlers.handle_time_callback(update, context)
    query.data = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    state = await booking_handlers.handle_booking_confirmation(
        update,
        context,
        booking_service=booking_service,
    )

    assert state is State.CHOOSING
    query.edit_message_text.assert_awaited_with(texts.MSG_BOOKING_LIMIT_REACHED.format(limit=4))
    booking_service.notify_admin_of_new_booking.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_flow_selects_and_cancels_appointment(mocker):
    chat_id = 504
    event_id = "a1a1a1a1a1a1a1a1a1a1a1a1a1_20300110T090000Z"
    appointments = [{
        "text": "10-01-2030 в 12:00",
        "callback_data": f"select_cancel:{event_id}",
        "etag": '"version-1"',
    }]
    event_map = {
        event_id: "10-01-2030 в 12:00 (Клиент записан (Анна))",
    }
    mocker.patch.object(
        cancellation_handlers.gc_services,
        "get_user_appointments",
        new_callable=AsyncMock,
        return_value=(appointments, event_map),
    )
    booking_service = SimpleNamespace(
        cancel_appointment=AsyncMock(return_value=True),
        notify_admin_of_cancellation=AsyncMock(),
    )
    context = _make_context({c.UD_NAME: "Анна"})
    update, message = _make_message_update(chat_id, texts.CANCEL_SESSION_TEXT)

    state = await cancellation_handlers.initiate_cancel_flow(update, context)

    assert state is State.CANCEL_DATE
    assert context.user_data[c.UD_CANCELLATION_DETAILS] == {
        "0": {
            "event_id": event_id,
            "details": event_map[event_id],
            "start_iso": None,
            "etag": '"version-1"',
            "booking_origin": "",
        },
    }
    cancel_keyboard = message.reply_text.await_args.kwargs["reply_markup"]
    callback_data = cancel_keyboard.inline_keyboard[0][0].callback_data
    assert len(callback_data.encode("utf-8")) <= 64
    assert event_id not in callback_data

    callback_update, query = _make_callback_update(
        chat_id,
        callback_data,
    )
    state = await cancellation_handlers.handle_cancel_callback(
        callback_update,
        context,
        booking_service=booking_service,
    )

    assert state is State.CONFIRMING_CANCELLATION
    booking_service.cancel_appointment.assert_not_awaited()
    query.data = f"cancel_one:confirm:{context.user_data[c.UD_CANCEL_CONFIRM_TOKEN]}"
    state = await cancellation_handlers.handle_cancel_callback(
        callback_update, context, booking_service=booking_service,
    )
    assert state is State.CHOOSING
    booking_service.cancel_appointment.assert_awaited_once_with(event_id, chat_id, expected_etag='"version-1"')
    booking_service.notify_admin_of_cancellation.assert_awaited_once_with(
        context.bot,
        chat_id,
        "Анна",
        "10-01-2030 в 12:00",
    )
    query.edit_message_text.assert_any_await(
        texts.MSG_CANCEL_SUCCESS.format(
            appointment_details="10-01-2030 в 12:00",
        ),
    )
    assert c.UD_CANCELLATION_DETAILS not in context.user_data


@pytest.mark.asyncio
async def test_cancellation_rejects_foreign_appointment():
    chat_id = 505
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_CANCELLATION_DETAILS: {
            "0": {
                "event_id": "event-2",
                "details": "10-01-2030 в 15:00",
                "etag": '"version-1"',
            },
        },
        c.UD_APPOINTMENT_CANCEL_TOKEN: "deadbeef",
    })
    booking_service = SimpleNamespace(
        cancel_appointment=AsyncMock(
            side_effect=AppointmentOwnershipError("foreign appointment")
        ),
        notify_admin_of_cancellation=AsyncMock(),
    )
    update, query = _make_callback_update(
        chat_id,
        "select_cancel:deadbeef:0",
    )

    state = await cancellation_handlers.handle_cancel_callback(
        update,
        context,
        booking_service=booking_service,
    )

    assert state is State.CONFIRMING_CANCELLATION
    query.data = f"cancel_one:confirm:{context.user_data[c.UD_CANCEL_CONFIRM_TOKEN]}"
    state = await cancellation_handlers.handle_cancel_callback(
        update, context, booking_service=booking_service,
    )
    assert state is State.CHOOSING
    assert context.bot.send_message.await_args.args[:2] == (
        chat_id,
        texts.MSG_APPOINTMENT_ACCESS_DENIED,
    )
    booking_service.notify_admin_of_cancellation.assert_not_awaited()
    assert c.UD_CANCELLATION_DETAILS not in context.user_data


@pytest.mark.asyncio
async def test_cancellation_rejects_expired_one_time_button():
    chat_id = 509
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_CANCELLATION_DETAILS: {
            "0": {
                "event_id": "event-1",
                "details": "10-01-2030 в 12:00",
            },
        },
        c.UD_APPOINTMENT_CANCEL_TOKEN: "cafebabe",
    })
    booking_service = SimpleNamespace(
        cancel_appointment=AsyncMock(return_value=True),
        notify_admin_of_cancellation=AsyncMock(),
    )
    update, query = _make_callback_update(
        chat_id,
        "select_cancel:deadbeef:0",
    )

    state = await cancellation_handlers.handle_cancel_callback(
        update,
        context,
        booking_service=booking_service,
    )

    assert state is State.CHOOSING
    booking_service.cancel_appointment.assert_not_awaited()
    assert query.edit_message_text.await_args.args[0] == texts.MSG_ACTION_EXPIRED


@pytest.mark.asyncio
async def test_cancel_all_requires_confirmation():
    chat_id = 507
    event_map = {
        "event-1": "10-01-2030 в 12:00",
        "event-2": "17-01-2030 в 12:00",
    }
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_CANCELLATION_DETAILS: event_map,
    })
    booking_service = SimpleNamespace(
        cancel_appointments=AsyncMock(),
        notify_admin_of_cancellation=AsyncMock(),
    )
    update, query = _make_callback_update(chat_id, "cancel_all:request")

    state = await cancellation_handlers.handle_cancel_callback(
        update,
        context,
        booking_service=booking_service,
    )

    assert state is State.CANCEL_DATE
    assert query.edit_message_text.await_args.args[0].startswith(
        texts.MSG_CONFIRM_CANCEL_ALL_APPOINTMENTS.format(count=2)
    )
    assert texts.MSG_CANCEL_CONFIRM_NOTICE in query.edit_message_text.await_args.args[0]
    assert c.UD_CANCEL_ALL_TOKEN in context.user_data
    booking_service.cancel_appointments.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_all_disables_recurring_rule_and_cancels_every_event(mocker, tmp_path):
    db = _make_database(tmp_path)
    chat_id = 508
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Анна"))
        RecurringBookingRepository(session).create_or_update(chat_id, 2, "12:00")
    finally:
        session.close()

    event_map = {
        "event-1": "10-01-2030 в 12:00",
        "event-2": "17-01-2030 в 12:00",
        "event-3": "24-01-2030 в 12:00",
        "event-4": "31-01-2030 в 12:00",
    }
    mocker.patch.object(
        cancellation_handlers.gc_services,
        "get_user_appointments",
        new_callable=AsyncMock,
        return_value=([], event_map),
    )
    booking_service = SimpleNamespace(
        cancel_appointments=AsyncMock(return_value=BulkCancellationResult(
            requested=4,
            cancelled=4,
            already_absent=0,
            failed=0,
        )),
        notify_admin_of_cancellation=AsyncMock(),
    )
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_CANCELLATION_DETAILS: event_map,
        c.UD_CANCEL_ALL_TOKEN: "deadbeef",
    })
    update, query = _make_callback_update(
        chat_id,
        "cancel_all:confirm:deadbeef",
    )

    state = await cancellation_handlers.handle_cancel_callback(
        update,
        context,
        booking_service=booking_service,
        db=db,
    )

    assert state is State.CHOOSING
    booking_service.cancel_appointments.assert_awaited_once_with(
        list(event_map),
        chat_id,
    )
    booking_service.notify_admin_of_cancellation.assert_awaited_once_with(
        context.bot,
        chat_id,
        "Анна",
        "все активные записи (4)",
    )
    session = db.get_session()
    try:
        assert RecurringBookingRepository(session).get_by_chat_id(chat_id) is None
    finally:
        session.close()
    assert query.edit_message_text.await_args.args[0] == (
        texts.MSG_CANCEL_ALL_SUCCESS.format(cancelled=4)
    )


@pytest.mark.asyncio
async def test_cancel_all_rejects_expired_confirmation(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 510
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_CANCELLATION_DETAILS: {"event-1": "10-01-2030 в 12:00"},
        c.UD_CANCEL_ALL_TOKEN: "cafebabe",
    })
    booking_service = SimpleNamespace(
        cancel_appointments=AsyncMock(),
        notify_admin_of_cancellation=AsyncMock(),
    )
    update, query = _make_callback_update(
        chat_id,
        "cancel_all:confirm:deadbeef",
    )

    state = await cancellation_handlers.handle_cancel_callback(
        update,
        context,
        booking_service=booking_service,
        db=db,
    )

    assert state is State.CHOOSING
    booking_service.cancel_appointments.assert_not_awaited()
    assert query.edit_message_text.await_args.args[0] == texts.MSG_ACTION_EXPIRED


@pytest.mark.asyncio
async def test_profile_is_preserved_when_calendar_write_is_uncertain(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 506
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Анна"))
    finally:
        session.close()

    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_PROFILE_DELETE_TOKEN: "deadbeef",
    }, db=db)
    booking_service = SimpleNamespace(
        cancel_all_user_appointments=AsyncMock(
            side_effect=gc_services.CalendarWriteUncertainError("unknown result")
        )
    )
    context.bot_data["scheduler_service"] = SimpleNamespace(
        delete_user_profile=AsyncMock(side_effect=gc_services.CalendarWriteUncertainError("unknown result")),
    )
    update, query = _make_callback_update(
        chat_id,
        "delete_confirm:all:deadbeef",
    )

    state = await handle_delete_confirmation(
        update,
        context,
        db=db,
        booking_service=booking_service,
    )

    assert state is State.EDIT_INFO_MENU
    assert _get_client(db, chat_id) is not None
    assert context.user_data[c.UD_NAME] == "Анна"
    assert "Удаление профиля остановлено" in query.edit_message_text.await_args.args[0]
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_deletion_rejects_expired_confirmation(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 511
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Анна"))
    finally:
        session.close()

    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_PROFILE_DELETE_TOKEN: "cafebabe",
    }, db=db)
    booking_service = SimpleNamespace(cancel_all_user_appointments=AsyncMock())
    update, query = _make_callback_update(
        chat_id,
        "delete_confirm:all:deadbeef",
    )

    state = await handle_delete_confirmation(
        update,
        context,
        db=db,
        booking_service=booking_service,
    )

    assert state is State.CHOOSING
    assert _get_client(db, chat_id) is not None
    booking_service.cancel_all_user_appointments.assert_not_awaited()
    assert query.edit_message_text.await_args.args[0] == texts.MSG_ACTION_EXPIRED
