"""Интеграционные тесты подписок и пользовательских напоминаний."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import texts
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database import (
    Client,
    ClientRepository,
    Database,
    RecurringBookingNoticeRepository,
    RecurringBookingRepository,
)
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.reminder_handlers import (
    _show_settings,
    handle_reminder_hour_selection,
    handle_reminder_hour_text_input,
)
from appointment_bot.handlers.states import State
from appointment_bot.scheduler_recurring import RecurringRuleDeletionResult
from appointment_bot.handlers.subscription_handlers import (
    handle_manage_subscription_choice,
    handle_sub_date_selection,
    handle_sub_frequency_selection,
    handle_sub_time_selection,
    handle_sub_booking_confirmation,
    handle_subscription_delete_confirmation,
    handle_subscription_menu,
)


def _make_database(tmp_path) -> Database:
    database_path = tmp_path / "subscription-flows.sqlite3"
    db = Database(f"sqlite:///{database_path.as_posix()}")
    db.migrate()
    return db


def _add_client(db: Database, chat_id: int, reminder_hours: int | None = None) -> None:
    session = db.get_session()
    try:
        ClientRepository(session).save(
            Client(
                chat_id=chat_id,
                name="Анна",
                reminder_hours=reminder_hours,
            )
        )
    finally:
        session.close()


def _get_client(db: Database, chat_id: int) -> Client | None:
    session = db.get_session()
    try:
        return ClientRepository(session).get_by_id(chat_id)
    finally:
        session.close()


def _get_subscription(db: Database, chat_id: int):
    session = db.get_session()
    try:
        return RecurringBookingRepository(session).get_by_chat_id(chat_id)
    finally:
        session.close()


def _make_context(user_data=None):
    return SimpleNamespace(
        user_data={} if user_data is None else user_data,
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def _make_message_update(chat_id: int, text: str):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=message,
        effective_message=message,
        callback_query=None,
    )
    return update, message


def _make_callback_update(chat_id: int, data: str):
    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        delete=AsyncMock(),
    )
    query = SimpleNamespace(
        data=data,
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=None,
        effective_message=message,
        callback_query=query,
    )
    return update, query


@pytest.mark.asyncio
async def test_subscription_flow_books_real_slot_and_persists_rule(mocker, booking_scenario):
    from appointment_bot.database_models import NotificationOutbox, PendingRecurringOperation
    from appointment_bot.notifications import NotificationService
    from appointment_bot.rescheduling import owned
    from appointment_bot.scheduler import SchedulerService
    from appointment_bot.services import BookingService

    db = booking_scenario.db
    chat_id = 601
    _add_client(db, chat_id)
    seed_completed_meeting(booking_scenario, chat_id)
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_TELEGRAM_CONTACT: "https://t.me/anna_test",
    })
    notifications = NotificationService(db)
    booking_service = BookingService(notifications, db=db)
    scheduler_service = SchedulerService(db, booking_service, notifications=notifications)
    context.bot_data = {"scheduler_service": scheduler_service, "notifications": notifications}
    context.job_queue = SimpleNamespace(run_once=Mock())
    update, message = _make_message_update(chat_id, texts.CREATE_SUBSCRIPTION_TEXT)
    selected_date = datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=2)
    date_str = selected_date.isoformat()
    event = booking_scenario.calendar.add_slot("free-subscription-slot", days=2, hour=11, minute=30)
    slot = booking_scenario.calendar.slot(event)
    range_search = mocker.patch(
        "appointment_bot.handlers.subscription_handlers.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={date_str: [slot]},
    )
    date_search = mocker.patch(
        "appointment_bot.handlers.subscription_handlers.gc_services.get_free_slots",
        new_callable=AsyncMock,
        return_value=[slot],
    )
    state = await handle_subscription_menu(update, context, db=db)
    assert state is State.MANAGE_SUBSCRIPTION

    state = await handle_manage_subscription_choice(
        update,
        context,
        db=db,
        booking_service=booking_service,
    )
    assert state is State.CHOOSING_SUB_FREQUENCY
    range_search.assert_not_awaited()
    frequency_update, _ = _make_callback_update(
        chat_id, f"sub_frequency:weekly:{context.user_data[c.UD_SUBSCRIPTION_FREQUENCY_TOKEN]}",
    )
    state = await handle_sub_frequency_selection(frequency_update, context)
    assert state is State.CHOOSING_SUB_DATE
    assert context.user_data[c.UD_SUBSCRIPTION_AVAILABLE_DATES] == [date_str]
    range_search.assert_awaited_once()

    callback_update, query = _make_callback_update(
        chat_id,
        f"sub_select_date:{date_str}",
    )
    state = await handle_sub_date_selection(callback_update, context)

    assert state is State.CHOOSING_SUB_TIME
    assert context.user_data[c.UD_SUBSCRIPTION_DATE] == date_str
    assert context.user_data[c.UD_SUBSCRIPTION_SLOTS] == [slot]

    query.data = "sub_time:11:30"
    state = await handle_sub_time_selection(
        callback_update,
        context,
        db=db,
    )

    assert state is State.CONFIRMING_SUBSCRIPTION
    assert _get_subscription(db, chat_id) is None
    assert not booking_scenario.calendar.writes
    token = context.user_data[c.UD_SUBSCRIPTION_CONFIRM_TOKEN]
    query.data = f"sub_booking:confirm:{token}"
    state = await handle_sub_booking_confirmation(
        callback_update, context, db=db, booking_service=booking_service,
    )
    assert state is State.CHOOSING
    subscription = _get_subscription(db, chat_id)
    assert subscription is not None
    assert subscription.day_of_week == selected_date.weekday()
    assert subscription.time == "11:30"
    assert c.UD_SUBSCRIPTION_DATE not in context.user_data
    assert c.UD_SUBSCRIPTION_SLOTS not in context.user_data
    assert date_search.await_count == 2
    assert [event_id for event_id, _ in booking_scenario.calendar.writes] == [slot["event_id"]]
    assert owned(booking_scenario.calendar.events[slot["event_id"]], chat_id)
    with db.get_session() as session:
        assert session.get(PendingRecurringOperation, chat_id) is None
        assert session.get(NotificationOutbox, booking_service.booking_notification_key(slot)) is not None
        assert session.get(NotificationOutbox, booking_service.booking_client_notification_key(slot)).status == "sent"
    context.job_queue.run_once.assert_called_once_with(
        scheduler_service.process_recurring_bookings,
        when=2,
        name=f"recurring_booking_refresh_{chat_id}",
    )
    opening = message.reply_text.await_args_list[0]
    assert texts.MSG_NO_SUBSCRIPTION in opening.args[0] and texts.MSG_MANAGE_SUBSCRIPTION_MENU in opening.args[0]
    assert opening.kwargs["reply_markup"].keyboard[0][0].text == texts.CREATE_SUBSCRIPTION_TEXT


@pytest.mark.asyncio
async def test_existing_subscription_can_be_changed_at_active_booking_limit(mocker, booking_scenario):
    db = booking_scenario.db
    chat_id = 606
    _add_client(db, chat_id)
    seed_completed_meeting(booking_scenario, chat_id)
    session = db.get_session()
    try:
        RecurringBookingRepository(session).create_or_update(chat_id, 1, "10:00")
    finally:
        session.close()

    target_date = datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=2)
    date_str = target_date.isoformat()
    slot = {
        "event_id": "replacement-slot",
        "etag": '"slot-version"',
        "time_str": "12:00",
        "start_obj": {"dateTime": f"{date_str}T12:00:00+03:00"},
        "end_obj": {"dateTime": f"{date_str}T13:00:00+03:00"},
    }
    range_search = mocker.patch(
        "appointment_bot.handlers.subscription_handlers.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={date_str: [slot]},
    )
    booking_service = SimpleNamespace(
        check_booking_limit=AsyncMock(return_value=True),
    )
    context = _make_context({c.UD_NAME: "Анна", c.UD_TELEGRAM_CONTACT: "https://t.me/anna_test"})
    update, _ = _make_message_update(chat_id, texts.CREATE_SUBSCRIPTION_TEXT)

    state = await handle_manage_subscription_choice(
        update,
        context,
        db=db,
        booking_service=booking_service,
    )

    assert state is State.CHOOSING_SUB_FREQUENCY
    frequency_update, _ = _make_callback_update(
        chat_id, f"sub_frequency:weekly:{context.user_data[c.UD_SUBSCRIPTION_FREQUENCY_TOKEN]}",
    )
    state = await handle_sub_frequency_selection(frequency_update, context)
    assert state is State.CHOOSING_SUB_DATE
    booking_service.check_booking_limit.assert_not_awaited()
    range_search.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("label", [texts.DELETE_SUBSCRIPTION_TEXT, texts.LEGACY_DELETE_SUBSCRIPTION_TEXT])
async def test_subscription_delete_flow_requires_confirmation(tmp_path, label):
    db = _make_database(tmp_path)
    chat_id = 602
    _add_client(db, chat_id)
    session = db.get_session()
    try:
        RecurringBookingRepository(session).create_or_update(chat_id, 4, "16:00")
    finally:
        session.close()
    context = _make_context()
    update, message = _make_message_update(chat_id, label)

    state = await handle_manage_subscription_choice(update, context, db=db)

    assert state is State.CONFIRMING_SUBSCRIPTION_DELETE
    assert _get_subscription(db, chat_id) is not None
    message.reply_text.assert_awaited_once()
    assert message.reply_text.await_args.args[0] == texts.MSG_CONFIRM_SUB_DELETE


@pytest.mark.asyncio
async def test_subscription_delete_confirmation_removes_rule_and_notices(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 607
    _add_client(db, chat_id)
    session = db.get_session()
    try:
        subscription = RecurringBookingRepository(session).create_or_update(
            chat_id,
            4,
            "16:00",
        )
        RecurringBookingNoticeRepository(session).mark_notified(
            subscription.id,
            "2030-01-04",
            "слот занят",
        )
        subscription_id = subscription.id
    finally:
        session.close()

    context = _make_context({c.UD_SUBSCRIPTION_DELETE_TOKEN: "deadbeef"})
    update, query = _make_callback_update(
        chat_id,
        "subscription_delete:confirm:deadbeef",
    )

    state = await handle_subscription_delete_confirmation(
        update,
        context,
        db=db,
    )

    assert state is State.CHOOSING
    assert _get_subscription(db, chat_id) is None
    session = db.get_session()
    try:
        assert RecurringBookingNoticeRepository(session).was_notified(
            subscription_id,
            "2030-01-04",
        ) is False
    finally:
        session.close()
    query.edit_message_text.assert_awaited_once_with(texts.MSG_SUB_DELETED)
    context.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_subscription_delete_can_cancel_only_automatic_appointments(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 609
    _add_client(db, chat_id)
    session = db.get_session()
    try:
        RecurringBookingRepository(session).create_or_update(chat_id, 4, "16:00")
    finally:
        session.close()

    deletion_result = RecurringRuleDeletionResult(
        rule_deleted=True,
        requested=2,
        cancelled=2,
        already_absent=0,
        failed=0,
    )
    scheduler_service = SimpleNamespace(
        delete_recurring_booking=AsyncMock(return_value=deletion_result),
    )
    booking_service = SimpleNamespace(
        notify_admin_of_cancellation=AsyncMock(),
    )
    context = _make_context({
        c.UD_NAME: "Анна",
        c.UD_SUBSCRIPTION_DELETE_TOKEN: "deadbeef",
    })
    context.bot_data = {"scheduler_service": scheduler_service}
    update, query = _make_callback_update(
        chat_id,
        "subscription_delete:cancel_automatic:deadbeef",
    )

    state = await handle_subscription_delete_confirmation(
        update,
        context,
        db=db,
        booking_service=booking_service,
    )

    assert state is State.CHOOSING
    scheduler_service.delete_recurring_booking.assert_awaited_once_with(
        chat_id,
        cancel_future_appointments=True,
    )
    booking_service.notify_admin_of_cancellation.assert_awaited_once_with(
        context.bot,
        chat_id,
        "Анна",
        "автоматические записи удалённого регулярного правила (2)",
    )
    assert query.edit_message_text.await_args.args[0] == (
        texts.MSG_SUB_DELETED_AND_AUTOMATIC_CANCELLED.format(cancelled=2)
    )


@pytest.mark.asyncio
async def test_subscription_delete_can_be_cancelled(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 608
    _add_client(db, chat_id)
    session = db.get_session()
    try:
        RecurringBookingRepository(session).create_or_update(chat_id, 4, "16:00")
    finally:
        session.close()

    context = _make_context({c.UD_SUBSCRIPTION_DELETE_TOKEN: "deadbeef"})
    update, query = _make_callback_update(
        chat_id,
        "subscription_delete:cancel:deadbeef",
    )

    state = await handle_subscription_delete_confirmation(
        update,
        context,
        db=db,
    )

    assert state is State.MANAGE_SUBSCRIPTION
    assert _get_subscription(db, chat_id) is not None
    query.edit_message_text.assert_awaited_once_with(texts.MSG_ACTION_CANCELED)


@pytest.mark.asyncio
async def test_subscription_delete_rejects_expired_confirmation(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 610
    _add_client(db, chat_id)
    session = db.get_session()
    try:
        RecurringBookingRepository(session).create_or_update(chat_id, 4, "16:00")
    finally:
        session.close()

    context = _make_context({c.UD_SUBSCRIPTION_DELETE_TOKEN: "cafebabe"})
    update, query = _make_callback_update(
        chat_id,
        "subscription_delete:keep:deadbeef",
    )

    state = await handle_subscription_delete_confirmation(
        update,
        context,
        db=db,
    )

    assert state is State.CHOOSING
    assert _get_subscription(db, chat_id) is not None
    assert query.edit_message_text.await_args.args[0] == texts.MSG_ACTION_EXPIRED


@pytest.mark.asyncio
async def test_subscription_rejects_invalid_callback_values(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 603
    _add_client(db, chat_id)
    date_str = "2030-01-02"
    slot = {
        "event_id": "valid-slot",
        "etag": '"slot-version"',
        "time_str": "11:30",
        "start_obj": {"dateTime": f"{date_str}T11:30:00+03:00"},
        "end_obj": {"dateTime": f"{date_str}T12:30:00+03:00"},
    }
    context = _make_context({
        c.UD_SUBSCRIPTION_AVAILABLE_DATES: [date_str],
    })
    update, query = _make_callback_update(
        chat_id,
        "sub_select_date:2030-01-03",
    )

    state = await handle_sub_date_selection(update, context)

    assert state is State.CHOOSING_SUB_DATE
    assert c.UD_SUBSCRIPTION_DATE not in context.user_data

    context.user_data[c.UD_SUBSCRIPTION_DATE] = date_str
    context.user_data[c.UD_SUBSCRIPTION_SLOTS] = [slot]
    query.data = "sub_time:13:30"
    booking_service = SimpleNamespace(
        check_booking_limit=AsyncMock(return_value=False),
        book_appointment=AsyncMock(return_value=True),
        notify_admin_of_new_booking=AsyncMock(),
    )
    state = await handle_sub_time_selection(
        update,
        context,
        db=db,
    )

    assert state is State.CHOOSING_SUB_TIME
    assert _get_subscription(db, chat_id) is None
    assert context.user_data[c.UD_SUBSCRIPTION_DATE] == date_str
    booking_service.book_appointment.assert_not_awaited()


@pytest.mark.asyncio
async def test_reminder_text_flow_persists_only_valid_hours(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 604
    _add_client(db, chat_id)
    context = _make_context()
    update, message = _make_message_update(chat_id, "6")
    await _show_settings(update, context, db, slot=1)

    state = await handle_reminder_hour_text_input(update, context, db=db)

    assert state is State.SETTING_REMINDER
    client = _get_client(db, chat_id)
    assert client is not None
    assert client.reminder_hours == 6

    await _show_settings(update, context, db, slot=1)
    message.text = "25"
    state = await handle_reminder_hour_text_input(update, context, db=db)

    assert state is State.SETTING_REMINDER
    client = _get_client(db, chat_id)
    assert client is not None
    assert client.reminder_hours == 6
    assert texts.MSG_INVALID_REMINDER_HOURS in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_reminder_callback_can_disable_existing_setting(tmp_path):
    db = _make_database(tmp_path)
    chat_id = 605
    _add_client(db, chat_id, reminder_hours=3)
    context = _make_context()
    update, query = _make_callback_update(chat_id, "")
    await _show_settings(update, context, db, slot=1)
    query.data = f"reminder:{context.user_data[c.UD_REMINDER_SETTINGS]['token']}:off"

    state = await handle_reminder_hour_selection(update, context, db=db)

    assert state is State.SETTING_REMINDER
    client = _get_client(db, chat_id)
    assert client is not None
    assert client.reminder_hours is None
    assert context.user_data[c.UD_REMINDER_SETTINGS]["slot"] is None
    assert "выключено" in str(query.edit_message_text.await_args.kwargs["reply_markup"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "callback_data",
    [
        "set_reminder:not-a-number",
        "set_reminder:25",
        "unexpected:3",
    ],
)
async def test_reminder_rejects_malformed_callback_without_changing_setting(
        tmp_path,
        callback_data,
):
    db = _make_database(tmp_path)
    chat_id = 606
    _add_client(db, chat_id, reminder_hours=3)
    context = _make_context()
    update, query = _make_callback_update(chat_id, callback_data)

    state = await handle_reminder_hour_selection(update, context, db=db)

    assert state is State.SETTING_REMINDER
    client = _get_client(db, chat_id)
    assert client is not None
    assert client.reminder_hours == 3
    assert "устарела" in query.edit_message_text.await_args.args[0].lower()
    assert context.user_data[c.UD_REMINDER_SETTINGS]["slot"] is None
