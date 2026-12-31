"""Отмена одной встречи: снимок, подтверждение и сохранение регулярного правила."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy import event as sql_event
from sqlalchemy.exc import OperationalError
from telegram.error import BadRequest, TimedOut

from appointment_bot import texts
from appointment_bot.database import Client, ClientRepository, RecurringBookingRepository
from appointment_bot.database_models import AppointmentActivity, NotificationOutbox, PendingRecurringOperation, RecurringBookingSkip
from appointment_bot.handlers import cancellation_handlers as handlers, common_utils
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.repositories import DatabaseOperationError, RecurringBookingSkipRepository
from appointment_bot.recurring_cancellation import RecurringCancellationService
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService, BulkCancellationResult


@pytest.fixture
def scenario(tmp_path, mocker, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "cancel-confirm.sqlite3")
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=123, name="Анна"))
        rule = RecurringBookingRepository(session).create_or_update(123, 3, "12:00")
        rule_id = rule.id
    finally:
        session.close()
    event = {
        "id": "a" * 1024 + "_20300110T090000Z", "etag": '"version-1"',
        "summary": "Клиент записан (Анна)",
        "start": {"dateTime": "2030-01-10T12:00:00+03:00"},
        "end": {"dateTime": "2030-01-10T13:00:00+03:00"},
        "extendedProperties": {"private": {
            "telegram_chat_id": "123", "booking_origin": "recurring",
            "recurring_subscription_id": str(rule_id),
        }},
    }
    option = {
        "text": "10-01-2030 в 12:00", "callback_data": f"select_cancel:{event['id']}",
        "start_iso": event["start"]["dateTime"], "etag": event["etag"], "booking_origin": "recurring",
    }
    listing = mocker.patch.object(
        handlers.gc_services, "get_user_appointments", new_callable=AsyncMock,
        return_value=([option], {event["id"]: "10-01-2030 в 12:00 (Клиент записан (Анна))"}),
    )
    get_event = mocker.patch.object(handlers.gc_services, "get_event", new_callable=AsyncMock, return_value=event)
    applied_writes = []

    async def apply_calendar_write(event_id, body, expected_etag=None, *, before_write=None):
        if before_write is not None:
            before_write()
        current = get_event.return_value
        if not current or current["id"] != event_id or current["etag"] != expected_etag:
            raise handlers.gc_services.CalendarConflictError("Synthetic ETag conflict")
        # Verification GET must observe the operation marker and free-slot body.
        updated = {**deepcopy(body), "id": event_id, "etag": '"version-2"', "status": "confirmed"}
        get_event.return_value = updated
        applied_writes.append(deepcopy(updated))
        return deepcopy(updated)

    write = mocker.patch.object(handlers.gc_services, "update_event", new=AsyncMock(side_effect=apply_calendar_write))
    service = BookingService()
    notify = mocker.patch.object(service, "notify_admin_of_cancellation", new_callable=AsyncMock)
    context = SimpleNamespace(
        user_data={c.UD_NAME: "Анна"}, bot=SimpleNamespace(send_message=AsyncMock()),
        bot_data={"scheduler_service": SchedulerService(db=db, booking_service=service)},
    )
    message = SimpleNamespace(text=texts.CANCEL_SESSION_TEXT, reply_text=AsyncMock())
    query = SimpleNamespace(
        data=None, message=SimpleNamespace(chat=SimpleNamespace(id=123), reply_text=AsyncMock()),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123, type="private"),
                             effective_user=SimpleNamespace(id=123), message=message, callback_query=None)
    yield SimpleNamespace(
        db=db, context=context, update=update, query=query, service=service, rule_id=rule_id,
        event=event, option=option, listing=listing, get_event=get_event, write=write, notify=notify,
        applied_writes=applied_writes, apply_calendar_write=apply_calendar_write,
    )
    db.engine.dispose()


def _rule_and_skips(s):
    session = s.db.get_session()
    try:
        rule = RecurringBookingRepository(session).get_by_chat_id(123)
        skips = RecurringBookingSkipRepository(session).get_dates(s.rule_id, "2030-01-01", "2030-12-31")
        return (rule.id, rule.day_of_week, rule.time), skips
    finally:
        session.close()


async def _preview(s):
    assert await handlers.initiate_cancel_flow(s.update, s.context) is State.CANCEL_DATE
    menu = s.update.message.reply_text.await_args.kwargs["reply_markup"]
    s.query.data = menu.inline_keyboard[0][0].callback_data
    s.update.message, s.update.callback_query = None, s.query
    state = await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)
    return state, s.context.user_data.get(c.UD_CANCEL_CONFIRM_TOKEN)


async def _action(s, action, token):
    s.query.data = f"cancel_one:{action}:{token}"
    return await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["manual", "recurring"])
async def test_selecting_appointment_only_opens_preview(scenario, origin):
    s = scenario
    s.option["booking_origin"] = origin
    state, _ = await _preview(s)
    assert state is State.CONFIRMING_CANCELLATION
    s.get_event.assert_not_awaited()
    s.write.assert_not_awaited()
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), set())
    text = s.query.edit_message_text.await_args.args[0]
    assert "10 января 2030 · 12:00" in text and "МСК" in text
    assert (texts.MSG_CANCEL_RECURRING_NOTICE in text) is (origin == "recurring")
    keyboard = s.query.edit_message_text.await_args.kwargs["reply_markup"]
    for row in keyboard.inline_keyboard:
        for button in row:
            assert len(button.callback_data.encode()) <= 64
            assert s.event["id"] not in button.callback_data


@pytest.mark.asyncio
async def test_keep_does_not_change_calendar_or_regular_rule(scenario):
    s = scenario
    _, token = await _preview(s)
    assert await _action(s, "keep", token) is State.CHOOSING
    s.get_event.assert_not_awaited()
    s.write.assert_not_awaited()
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), set())
    assert s.query.edit_message_text.await_args.args[0] == texts.MSG_CANCEL_APPOINTMENT_KEPT
    await _action(s, "confirm", token)
    s.write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["manual", "recurring"])
async def test_confirm_cancels_only_once_and_records_skip_without_disabling_rule(scenario, origin):
    s = scenario
    s.event["extendedProperties"]["private"]["booking_origin"] = origin
    s.option["booking_origin"] = origin
    _, token = await _preview(s)
    assert await _action(s, "confirm", token) is State.CHOOSING
    s.write.assert_awaited_once()
    event_id, body = s.write.await_args.args
    etag = s.write.await_args.kwargs["expected_etag"]
    assert event_id == s.event["id"] and etag == '"version-1"'
    assert body["start"] == s.event["start"]
    assert body["end"] == s.event["end"]
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), {"2030-01-10"})
    with s.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 123) is None
    assert len(s.applied_writes) == 1
    assert s.applied_writes[0]["summary"] == handlers.gc_services.settings.FREE_SLOT_SUMMARY
    s.notify.assert_awaited_once()
    await _action(s, "confirm", token)
    assert s.write.await_count == 1
    assert s.query.edit_message_text.await_args.args[0] == texts.MSG_CANCEL_CONFIRM_EXPIRED


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["moved", "version", "missing", "owner", "api_unavailable"])
async def test_changed_or_inaccessible_appointment_is_not_cancelled(scenario, change):
    s = scenario
    _, token = await _preview(s)
    fresh = deepcopy(s.event)
    expected_message = texts.MSG_CANCEL_APPOINTMENT_CHANGED
    if change == "moved":
        fresh["start"]["dateTime"] = "2030-01-11T14:00:00+03:00"
        fresh["etag"] = '"version-2"'
    elif change == "version":
        fresh["etag"] = '"version-2"'
    elif change == "missing":
        fresh = None
        expected_message = texts.MSG_APPOINTMENT_NOT_FOUND
    elif change == "owner":
        fresh["extendedProperties"]["private"]["telegram_chat_id"] = "456"
        expected_message = texts.MSG_APPOINTMENT_ACCESS_DENIED
    else:
        s.get_event.side_effect = handlers.gc_services.CalendarServiceError("Offline")
        expected_message = texts.MSG_CALENDAR_UNAVAILABLE
    s.get_event.return_value = fresh
    await _action(s, "confirm", token)
    s.write.assert_not_awaited()
    s.notify.assert_not_awaited()
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), set())
    assert s.context.bot.send_message.await_args.args[1] == expected_message


@pytest.mark.asyncio
async def test_back_refreshes_list_and_rejects_previous_confirmation(scenario):
    s = scenario
    _, token = await _preview(s)
    s.listing.return_value = ([{
        **s.option, "callback_data": "select_cancel:new-event", "etag": '"new-version"',
        "start_iso": "2030-01-11T14:00:00+03:00", "text": "11-01-2030 в 14:00",
    }], {"new-event": "11-01-2030 в 14:00"})
    assert await _action(s, "back", token) is State.VIEWING_APPOINTMENTS
    assert s.listing.await_count == 2
    assert c.UD_APPOINTMENTS_MENU_TOKEN in s.context.user_data
    assert "14:00" in s.query.edit_message_text.await_args.args[0]
    assert not any(key in s.context.user_data for key in (
        c.UD_CANCELLATION_DETAILS, c.UD_CANCEL_PREVIEW, c.UD_CANCEL_CONFIRM_TOKEN,
        c.UD_CANCEL_REASON_DRAFT, c.UD_CANCEL_REASON_TOKEN, c.UD_APPOINTMENT_CANCEL_TOKEN,
    ))
    await _action(s, "confirm", token)
    s.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_list_on_return_clears_preview(scenario):
    s = scenario
    _, token = await _preview(s)
    s.listing.return_value = ([], {})
    assert await _action(s, "back", token) is State.VIEWING_APPOINTMENTS
    assert c.UD_CANCEL_CONFIRM_TOKEN not in s.context.user_data
    assert c.UD_CANCEL_PREVIEW not in s.context.user_data
    s.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_menu_switch_invalidates_cancel_confirmation(scenario):
    s = scenario
    _, token = await _preview(s)
    common_utils.clear_user_conversation_data(s.context)
    await _action(s, "confirm", token)
    s.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_snapshot_version_cannot_open_destructive_confirmation(scenario):
    s = scenario
    s.option["etag"] = None
    state, token = await _preview(s)
    assert state is State.CHOOSING and token is None
    s.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_notification_failure_does_not_report_failed_cancellation(scenario):
    s = scenario
    _, token = await _preview(s)
    s.notify.side_effect = BadRequest("notification unavailable")
    assert await _action(s, "confirm", token) is State.CHOOSING
    assert "✅ Встреча отменена:" in s.context.bot.send_message.await_args.args[1]
    await _action(s, "confirm", token)
    assert s.write.await_count == 1


@pytest.mark.asyncio
async def test_skip_failure_prevents_calendar_mutation_and_preserves_original(scenario, caplog):
    s = scenario
    _, token = await _preview(s)
    private_value = "synthetic-journal-value-must-not-leak"

    def fail_skip(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO recurring_booking_skips"):
            raise OperationalError("synthetic skip insert", {"payload": private_value}, RuntimeError(private_value))

    sql_event.listen(s.db.engine, "before_cursor_execute", fail_skip)
    try:
        await _action(s, "confirm", token)
    finally:
        sql_event.remove(s.db.engine, "before_cursor_execute", fail_skip)
    s.write.assert_not_awaited()
    assert s.get_event.return_value == s.event
    assert not s.applied_writes
    assert "отменена" not in s.context.bot.send_message.await_args.args[1]
    assert private_value not in caplog.text
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), set())
    with s.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 123) is None
        assert not session.query(AppointmentActivity).count()
        assert not session.query(NotificationOutbox).count()
    await _action(s, "confirm", token)
    s.write.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["page", "decline_bulk"])
async def test_empty_refreshed_list_removes_old_actions(scenario, action):
    s = scenario
    await handlers.initiate_cancel_flow(s.update, s.context)
    old_selection = s.update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    s.update.message, s.update.callback_query = None, s.query
    if action == "decline_bulk":
        s.query.data = "cancel_all:request"
        await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)
        s.query.data = f"cancel_all:cancel:{s.context.user_data[c.UD_CANCEL_ALL_TOKEN]}"
    else:
        s.query.data = "cancel_page:1"
    s.listing.return_value = ([], {})

    state = await handlers.handle_cancel_callback(
        s.update, s.context, booking_service=s.service, db=s.db,
    )

    if action == "decline_bulk":
        assert state is State.VIEWING_APPOINTMENTS
        assert "записей пока нет" in s.query.edit_message_text.await_args.args[0]
        assert c.UD_APPOINTMENTS_MENU_TOKEN in s.context.user_data
        s.context.bot.send_message.assert_not_awaited()
    else:
        assert state is State.CHOOSING
        assert s.query.edit_message_text.await_args.args[0] == texts.MSG_NO_APPOINTMENTS_TO_CANCEL
        assert s.context.bot.send_message.await_args.kwargs["reply_markup"] == handlers.keyboards.main_menu_keyboard(123)
    assert c.UD_CANCELLATION_DETAILS not in s.context.user_data
    assert c.UD_APPOINTMENT_CANCEL_TOKEN not in s.context.user_data
    assert c.UD_CANCEL_ALL_TOKEN not in s.context.user_data
    s.query.data = old_selection
    await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)
    s.write.assert_not_awaited()
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), set())


async def _bulk_confirmation(s):
    await handlers.initiate_cancel_flow(s.update, s.context)
    s.update.message, s.update.callback_query = None, s.query
    s.query.data = "cancel_all:request"
    assert await handlers.handle_cancel_callback(
        s.update, s.context, booking_service=s.service, db=s.db,
    ) is State.CANCEL_DATE
    s.query.data = f"cancel_all:confirm:{s.context.user_data[c.UD_CANCEL_ALL_TOKEN]}"


@pytest.mark.asyncio
@pytest.mark.parametrize("counts,delivery_failure", [
    ((4, 0, 0), None), ((2, 1, 1), None), ((0, 4, 0), None), ((0, 0, 4), None),
    ((4, 0, 0), "admin"), ((2, 1, 1), "admin"),
    ((4, 0, 0), "edit"), ((2, 1, 1), "edit"),
], ids=["success", "partial", "already_absent", "failed", "success_notify_error",
        "partial_notify_error", "success_edit_error", "partial_edit_error"])
async def test_bulk_result_stays_accurate_and_is_not_repeated(scenario, mocker, counts, delivery_failure):
    s = scenario
    await _bulk_confirmation(s)
    cancelled, absent, failed = counts
    result = BulkCancellationResult(4, cancelled, absent, failed)
    # После подтверждения используется свежий список, а не снимок из первого меню.
    event_map = {f"fresh-event-{index}": "Встреча" for index in range(4)}
    s.listing.return_value = ([], event_map)

    async def cancel(event_ids, chat_id):
        with s.db.get_session() as session:
            assert RecurringBookingRepository(session).get_by_chat_id(chat_id) is None
        assert event_ids == list(event_map)
        return result

    cancel_many = mocker.patch.object(s.service, "cancel_appointments", new=AsyncMock(side_effect=cancel))
    expected = (
        texts.MSG_CANCEL_ALL_PARTIAL.format(cancelled=cancelled + absent, total=4, failed=failed)
        if failed else texts.MSG_CANCEL_ALL_SUCCESS.format(cancelled=cancelled + absent)
    )
    if delivery_failure == "admin":
        s.notify.side_effect = BadRequest("notification unavailable")
    elif delivery_failure == "edit":
        async def edit_message(text, **kwargs):
            if text == expected:
                raise BadRequest("message cannot be edited")
        s.query.edit_message_text.side_effect = edit_message

    assert await handlers.handle_cancel_callback(
        s.update, s.context, booking_service=s.service, db=s.db,
    ) is State.CHOOSING

    cancel_many.assert_awaited_once_with(list(event_map), 123)
    if cancelled:
        s.notify.assert_awaited_once_with(s.context.bot, 123, "Анна", f"все активные записи ({cancelled})")
    else:
        s.notify.assert_not_awaited()
    if delivery_failure:
        assert s.context.bot.send_message.await_args.args[1] == expected
    else:
        assert s.query.edit_message_text.await_args.args[0] == expected
    assert s.context.bot.send_message.await_args.kwargs["reply_markup"] == handlers.keyboards.main_menu_keyboard(123)
    assert c.UD_CANCEL_ALL_TOKEN not in s.context.user_data
    await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)
    assert cancel_many.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["rule_database", "calendar", "empty"])
async def test_bulk_preparation_failure_or_empty_calendar_never_calls_cancel(scenario, mocker, problem):
    s = scenario
    await _bulk_confirmation(s)
    cancel_many = mocker.patch.object(s.service, "cancel_appointments", new=AsyncMock())
    if problem == "rule_database":
        mocker.patch.object(
            s.context.bot_data["scheduler_service"], "delete_recurring_booking",
            new=AsyncMock(side_effect=DatabaseOperationError("database unavailable")),
        )
        expected = texts.MSG_CANCEL_ALL_PREPARE_ERROR
    elif problem == "calendar":
        s.listing.side_effect = handlers.gc_services.CalendarServiceError("calendar unavailable")
        expected = texts.MSG_CALENDAR_UNAVAILABLE
    else:
        s.listing.return_value = ([], {})
        expected = texts.MSG_NO_APPOINTMENTS_TO_CANCEL

    assert await handlers.handle_cancel_callback(
        s.update, s.context, booking_service=s.service, db=s.db,
    ) is State.CHOOSING

    cancel_many.assert_not_awaited()
    s.notify.assert_not_awaited()
    s.write.assert_not_awaited()
    assert c.UD_CANCEL_ALL_TOKEN not in s.context.user_data
    if problem == "empty":
        assert s.query.edit_message_text.await_args.args[0] == expected
    else:
        assert s.context.bot.send_message.await_args.args[1] == expected
    with s.db.get_session() as session:
        rule = RecurringBookingRepository(session).get_by_chat_id(123)
        assert (rule is not None) == (problem == "rule_database")
    if problem == "rule_database":
        s.listing.assert_awaited_once()  # До отключения правила новый список не читается.


@pytest.mark.asyncio
async def test_uncertain_single_write_is_reported_without_retry(scenario):
    s = scenario
    _, token = await _preview(s)
    s.write.side_effect = handlers.gc_services.CalendarWriteUncertainError("unknown write result")

    assert await _action(s, "confirm", token) is State.CHOOSING

    message = s.context.bot.send_message.await_args.args[1]
    assert "Отмена ещё проверяется" in message and "повторять действие не нужно" in message
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), {"2030-01-10"})
    with s.db.get_session() as session:
        assert json.loads(session.get(PendingRecurringOperation, 123).payload)["phase"] == "release"
        assert not session.query(AppointmentActivity).count()
    assert not s.applied_writes
    s.notify.assert_not_awaited()
    await _action(s, "confirm", token)
    s.write.assert_awaited_once()
    s.write.side_effect = s.apply_calendar_write
    assert await RecurringCancellationService(s.db, s.service).resume(123)
    assert len(s.applied_writes) == 1
    with s.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 123) is None
        assert session.get(RecurringBookingSkip, (s.rule_id, "2030-01-10")) is not None


@pytest.mark.asyncio
async def test_unexpected_callback_error_clears_state_and_restores_menu(scenario):
    s = scenario
    await handlers.initiate_cancel_flow(s.update, s.context)
    s.update.message, s.update.callback_query = None, s.query
    s.query.data = "cancel_page:not-a-number"

    assert await handlers.handle_cancel_callback(
        s.update, s.context, booking_service=s.service, db=s.db,
    ) is State.CHOOSING

    assert s.context.bot.send_message.await_args.args[1] == texts.MSG_CANCEL_UNEXPECTED_ERROR
    assert s.context.bot.send_message.await_args.kwargs["reply_markup"] == handlers.keyboards.main_menu_keyboard(123)
    assert c.UD_CANCELLATION_DETAILS not in s.context.user_data
    assert c.UD_APPOINTMENT_CANCEL_TOKEN not in s.context.user_data
    s.write.assert_not_awaited()


async def _prepare_cancel(s, scope, mocker):
    if scope == "single":
        _, token = await _preview(s)
        s.query.data = f"cancel_one:confirm:{token}"
        operation = s.write
        progress = "Отменяю выбранную встречу…"
        token_key = c.UD_CANCEL_CONFIRM_TOKEN
    else:
        await _bulk_confirmation(s)
        operation = mocker.patch.object(s.service, "cancel_appointments", new=AsyncMock(
            return_value=BulkCancellationResult(1, 1, 0, 0),
        ))
        progress = texts.MSG_CANCELLING_ALL_APPOINTMENTS
        token_key = c.UD_CANCEL_ALL_TOKEN
    s.context.user_data[c.UD_CANCEL_REASON_DRAFT]["reason"] = "Отпуск"
    return operation, progress, token_key


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "bulk"])
@pytest.mark.parametrize("stage", ["answer", "progress"])
@pytest.mark.parametrize("error_type", [BadRequest, TimedOut])
async def test_cancel_survives_telegram_feedback_failure_once(scenario, mocker, scope, stage, error_type):
    s = scenario
    operation, progress, token_key = await _prepare_cancel(s, scope, mocker)

    async def fail_once(*args, **kwargs):
        assert token_key not in s.context.user_data
        raise error_type("Synthetic Telegram feedback failure")

    if stage == "answer":
        s.query.answer.side_effect = fail_once
    else:
        async def edit(text, **kwargs):
            if text == progress:
                await fail_once()
        s.query.edit_message_text.side_effect = edit

    assert await handlers.handle_cancel_callback(
        s.update, s.context, booking_service=s.service, db=s.db,
    ) is State.CHOOSING
    operation.assert_awaited_once()
    if scope == "single":
        assert s.write.await_args.kwargs["expected_etag"] == s.event["etag"]
        assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), {"2030-01-10"})
    else:
        operation.assert_awaited_once_with([s.event["id"]], 123, cancellation_reason="Отпуск")
    assert s.notify.await_args.kwargs["cancellation_reason"] == "Отпуск"
    s.query.answer.side_effect = None
    await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)
    operation.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "bulk"])
@pytest.mark.parametrize("stage", ["answer", "progress"])
async def test_cancel_does_not_suppress_task_cancellation(scenario, mocker, scope, stage):
    s = scenario
    operation, _, token_key = await _prepare_cancel(s, scope, mocker)
    target = s.query.answer if stage == "answer" else s.query.edit_message_text
    target.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)
    operation.assert_not_awaited()
    assert token_key not in s.context.user_data
    assert _rule_and_skips(s) == ((s.rule_id, 3, "12:00"), set())


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "bulk"])
async def test_repeated_cancel_while_answer_pending_cannot_repeat_or_drop_reason(scenario, mocker, scope):
    s = scenario
    operation, _, token_key = await _prepare_cancel(s, scope, mocker)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_answer(*args, **kwargs):
        if not started.is_set():
            assert token_key not in s.context.user_data
            started.set()
            await release.wait()
            raise TimedOut("Synthetic delayed callback")

    s.query.answer.side_effect = delayed_answer
    pending = asyncio.create_task(handlers.handle_cancel_callback(
        s.update, s.context, booking_service=s.service, db=s.db,
    ))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await handlers.handle_cancel_callback(s.update, s.context, booking_service=s.service, db=s.db)
        operation.assert_not_awaited()
    finally:
        release.set()
        await asyncio.wait_for(pending, 1)
    operation.assert_awaited_once()
    assert s.notify.await_args.kwargs["cancellation_reason"] == "Отпуск"
