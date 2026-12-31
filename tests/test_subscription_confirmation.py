"""Подтверждение регулярного расписания без случайной замены или двойной записи."""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import seed_completed_meeting
import pytest_asyncio
from telegram.error import BadRequest, TimedOut

from appointment_bot import bot_keyboards, texts
from appointment_bot.notifications import NotificationService
from appointment_bot.database_models import NotificationOutbox
from appointment_bot.rescheduling import owned
from appointment_bot.database import Client, ClientRepository, Database, RecurringBookingRepository
from appointment_bot.handlers import common_utils, subscription_handlers as handlers
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from appointment_bot.repositories import DatabaseOperationError


DATABASE_RECOVERY_MESSAGE = (
    "Не удалось проверить результат изменения расписания. Не повторяйте запись сразу: "
    "проверьте встречи позже или свяжитесь с терапевтом."
)


@pytest.mark.asyncio
async def test_final_regular_slot_check_uses_current_absence_filter(monkeypatch):
    absence = object()
    selected = {"event_id": "synthetic", "etag": '"v1"', "time_str": "12:00"}
    context = SimpleNamespace(bot_data={"absence_service": absence})
    read = AsyncMock(return_value=[selected])
    monkeypatch.setattr(handlers.gc_services, "get_free_slots", read)
    preview = {"slot": selected, "date": "2030-01-10", "time": "12:00"}

    assert await handlers._confirmed_sub_slot(preview, context) is selected
    read.assert_awaited_once_with("2030-01-10", absence_service=absence)

    read.return_value = []
    with pytest.raises(handlers.gc_services.CalendarConflictError):
        await handlers._confirmed_sub_slot(preview, context)


def _set_rule(db, day=1, time="09:00"):
    session = db.get_session()
    try:
        repo = RecurringBookingRepository(session)
        if day is None:
            repo.delete_by_chat_id(123)
        else:
            repo.create_or_update(123, day, time)
    finally:
        session.close()


@pytest_asyncio.fixture
async def scenario(booking_scenario, mocker):
    db = booking_scenario.db
    with db.get_session() as session:
        ClientRepository(session).save(Client(chat_id=123, name="Анна"))
    seed_completed_meeting(booking_scenario, 123)
    transport = booking_scenario.calendar
    old_day = (transport.today + datetime.timedelta(days=2)).weekday()
    _set_rule(db, old_day)
    old_rule = handlers._subscription_snapshot(db, 123)
    initial_booking = BookingService(db=db)
    for event_id, days, hour, marker in (("manual", 4, 15, None), ("old-auto", 2, 9, old_rule[0])):
        event = transport.add_slot(event_id, days=days, hour=hour)
        await initial_booking.book_appointment(123, "Анна", None, transport.slot(event), recurring_subscription_id=marker)
    event = transport.add_slot("a" * 980 + "_synthetic-instance", days=3)
    slot = transport.slot(event)
    date = datetime.date.fromisoformat(event["start"]["dateTime"][:10]).isoformat()
    notifications = NotificationService(db)
    service = BookingService(notifications, db=db)
    for name in ("check_booking_limit", "book_appointment", "cancel_appointments",
                 "notify_admin_of_new_booking", "notify_admin_of_cancellation"):
        mocker.spy(service, name)
    scheduler = SchedulerService(db=db, booking_service=service, notifications=notifications)
    context = SimpleNamespace(
        user_data={
            c.UD_NAME: "Анна", c.UD_SUBSCRIPTION_DATE: date,
            c.UD_SUBSCRIPTION_SLOTS: [slot], c.UD_SUBSCRIPTION_AVAILABLE_DATES: [date],
        },
        bot=SimpleNamespace(send_message=AsyncMock()),
        bot_data={"scheduler_service": scheduler, "notifications": notifications},
        job_queue=SimpleNamespace(run_once=Mock()),
    )
    query = SimpleNamespace(
        data="sub_time:12:00", answer=AsyncMock(), edit_message_text=AsyncMock(),
        message=SimpleNamespace(chat=SimpleNamespace(id=123)),
    )
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=123))
    calendar = mocker.patch.object(handlers.gc_services, "get_free_slots", new_callable=AsyncMock, return_value=[slot])
    appointments = mocker.spy(handlers.gc_services, "get_raw_user_appointments")
    transport.writes.clear()
    yield SimpleNamespace(
        db=db, update=update, context=context, query=query, service=service,
        scheduler=scheduler, slot=slot, calendar=calendar, appointments=appointments, old_rule=old_rule,
        transport=transport, date=date, notifications=notifications,
    )

async def _preview(s):
    s.query.data = "sub_time:12:00"
    state = await handlers.handle_sub_time_selection(s.update, s.context, db=s.db)
    assert state is State.CONFIRMING_SUBSCRIPTION
    return s.context.user_data[c.UD_SUBSCRIPTION_CONFIRM_TOKEN]


async def _action(s, action, token):
    s.query.data = f"sub_booking:{action}:{token}"
    return await handlers.handle_sub_booking_confirmation(
        s.update, s.context, db=s.db, booking_service=s.service,
    )


def _assert_no_changes(s):
    assert handlers._subscription_snapshot(s.db, 123) == s.old_rule
    assert not s.transport.writes


def _assert_replaced_once(s):
    assert [event_id for event_id, _ in s.transport.writes] == [s.slot["event_id"], "old-auto"]
    assert owned(s.transport.events[s.slot["event_id"]], 123)
    assert owned(s.transport.events["manual"], 123)
    assert not owned(s.transport.events["old-auto"], 123)
    assert handlers._subscription_snapshot(s.db, 123)[1:] == (
        datetime.date.fromisoformat(s.date).weekday(), "12:00", 1, s.date, None, None,
    )

@pytest.mark.asyncio
async def test_preview_shows_replacement_consequences_without_writes(scenario):
    s = scenario
    await _preview(s)
    _assert_no_changes(s)
    s.calendar.assert_not_awaited()
    s.appointments.assert_not_awaited()
    text = s.query.edit_message_text.await_args.args[0]
    assert handlers.format_booking_date(s.date, relative=False) in text and "12:00" in text
    assert "09:00" in text and "Будущие автозаписи прежнего расписания отменятся" in text
    assert "Обычные записи" in text and "сохранятся" in text
    assert "МСК" in text
    keyboard = s.query.edit_message_text.await_args.kwargs["reply_markup"]
    assert all(len(button.callback_data.encode()) <= 64 for row in keyboard.inline_keyboard for button in row)
    # Снимок не должен меняться вместе со списком времён.
    s.slot["etag"] = '"mutated"'
    assert s.context.user_data[c.UD_SUBSCRIPTION_PREVIEW]["slot"]["etag"] == s.transport.events[s.slot["event_id"]]["etag"]


@pytest.mark.asyncio
async def test_cancel_preserves_existing_schedule_and_appointments(scenario):
    s = scenario
    token = await _preview(s)
    assert await _action(s, "cancel", token) is State.CHOOSING
    _assert_no_changes(s)
    s.calendar.assert_not_awaited()
    assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in s.context.user_data
    assert c.UD_SUBSCRIPTION_PREVIEW not in s.context.user_data


@pytest.mark.asyncio
async def test_confirmation_replaces_once_and_preserves_manual_bookings(scenario):
    s = scenario
    token = await _preview(s)
    assert await _action(s, "confirm", token) is State.CHOOSING
    _assert_replaced_once(s)
    s.context.job_queue.run_once.assert_called_once()
    await _action(s, "confirm", token)
    _assert_replaced_once(s)
    assert s.query.edit_message_text.await_args.args[0] == texts.MSG_SUB_CONFIRM_EXPIRED

@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["answer", "progress"])
@pytest.mark.parametrize("error_type", [BadRequest, TimedOut])
async def test_recurring_confirmation_survives_telegram_feedback_failure_once(scenario, stage, error_type):
    s = scenario
    token = await _preview(s)
    target = s.query.answer if stage == "answer" else s.query.edit_message_text

    async def feedback_failure(*args, **kwargs):
        assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in s.context.user_data
        raise error_type("Synthetic Telegram feedback failure")

    target.side_effect = feedback_failure
    assert await _action(s, "confirm", token) is State.CHOOSING
    _assert_replaced_once(s)
    target.side_effect = None
    await _action(s, "confirm", token)
    _assert_replaced_once(s)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["answer", "progress"])
async def test_recurring_confirmation_does_not_suppress_task_cancellation(scenario, stage):
    s = scenario
    token = await _preview(s)
    target = s.query.answer if stage == "answer" else s.query.edit_message_text
    target.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _action(s, "confirm", token)
    _assert_no_changes(s)
    assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in s.context.user_data


@pytest.mark.asyncio
async def test_repeated_recurring_confirmation_while_answer_pending_never_duplicates(scenario):
    s = scenario
    token = await _preview(s)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_answer(*args, **kwargs):
        if not started.is_set():
            assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in s.context.user_data
            started.set()
            await release.wait()
            raise TimedOut("Synthetic delayed callback")

    s.query.answer.side_effect = delayed_answer
    pending = asyncio.create_task(_action(s, "confirm", token))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await _action(s, "confirm", token)
        _assert_no_changes(s)
    finally:
        release.set()
        await asyncio.wait_for(pending, 1)
    _assert_replaced_once(s)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["keep", "cancel_automatic"])
@pytest.mark.parametrize("error_type", [BadRequest, TimedOut])
async def test_recurring_deletion_survives_callback_failure_once(scenario, mocker, action, error_type):
    s = scenario
    token = common_utils.issue_action_token(s.context, c.UD_SUBSCRIPTION_DELETE_TOKEN)
    s.query.data = f"subscription_delete:{action}:{token}"
    remove = mocker.spy(s.scheduler, "delete_recurring_booking")
    s.query.answer.side_effect = error_type("Synthetic Telegram feedback failure")
    assert await handlers.handle_subscription_delete_confirmation(
        s.update, s.context, db=s.db, booking_service=s.service,
    ) is State.CHOOSING
    assert not handlers._subscription_snapshot(s.db, 123)
    remove.assert_awaited_once_with(123, cancel_future_appointments=action == "cancel_automatic")
    if action == "cancel_automatic":
        s.service.cancel_appointments.assert_awaited_once_with(["old-auto"], 123)
    else:
        s.service.cancel_appointments.assert_not_awaited()
    s.query.answer.side_effect = None
    await handlers.handle_subscription_delete_confirmation(s.update, s.context, db=s.db, booking_service=s.service)
    remove.assert_awaited_once()


@pytest.mark.asyncio
async def test_recurring_deletion_does_not_suppress_task_cancellation(scenario, mocker):
    s = scenario
    token = common_utils.issue_action_token(s.context, c.UD_SUBSCRIPTION_DELETE_TOKEN)
    s.query.data = f"subscription_delete:cancel_automatic:{token}"
    remove = mocker.spy(s.scheduler, "delete_recurring_booking")
    s.query.answer.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await handlers.handle_subscription_delete_confirmation(s.update, s.context, db=s.db, booking_service=s.service)
    remove.assert_not_awaited()
    _assert_no_changes(s)
    assert c.UD_SUBSCRIPTION_DELETE_TOKEN not in s.context.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["gone", "etag", "event", "time"])
async def test_changed_slot_does_not_cancel_old_appointments(scenario, kind):
    s = scenario
    token = await _preview(s)
    changes = {"etag": {"etag": '"new-version"'}, "event": {"event_id": "other"}, "time": {"time_str": "13:00"}}
    s.calendar.return_value = [] if kind == "gone" else [{**s.slot, **changes[kind]}]
    await _action(s, "confirm", token)
    _assert_no_changes(s)
    assert s.query.edit_message_text.await_args.args[0] == texts.MSG_SUB_TIME_NOT_AVAILABLE


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["modified", "deleted", "created"])
async def test_rule_changed_since_preview_is_not_overwritten(scenario, change):
    s = scenario
    if change == "created":
        _set_rule(s.db, day=None)
    token = await _preview(s)
    _set_rule(s.db, day=None if change == "deleted" else 5, time="14:00")
    changed_rule = handlers._subscription_snapshot(s.db, 123)
    await _action(s, "confirm", token)
    assert handlers._subscription_snapshot(s.db, 123) == changed_rule
    assert not s.transport.writes
    s.service.cancel_appointments.assert_not_awaited()
    s.service.book_appointment.assert_not_awaited()
    assert s.query.edit_message_text.await_args.args[0] == texts.MSG_SUB_RULE_CHANGED


@pytest.mark.asyncio
async def test_back_to_time_refreshes_slots_and_invalidates_confirmation(scenario):
    s = scenario
    token = await _preview(s)
    assert await _action(s, "time", token) is State.CHOOSING_SUB_TIME
    s.calendar.assert_awaited_once_with(s.date)
    _assert_no_changes(s)
    new_token = await _preview(s)
    assert new_token != token
    await _action(s, "confirm", token)
    _assert_no_changes(s)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["confirmation", "times"])
async def test_back_to_dates_refreshes_availability(scenario, mocker, source):
    s = scenario
    mocker.patch.object(handlers, "_sub_date_range", return_value=(datetime.date(2030, 1, 1), datetime.date(2030, 1, 31)))
    search = mocker.patch.object(
        handlers.gc_services, "get_free_slots_for_date_range", new_callable=AsyncMock,
        return_value={"2030-01-11": [s.slot]},
    )
    if source == "confirmation":
        token = await _preview(s)
        state = await _action(s, "date", token)
    else:
        s.query.data = "sub_time:back"
        state = await handlers.handle_sub_time_selection(s.update, s.context, db=s.db)
    assert state is State.CHOOSING_SUB_DATE
    _assert_no_changes(s)
    search.assert_awaited_once()
    assert s.context.user_data[c.UD_SUBSCRIPTION_AVAILABLE_DATES] == ["2030-01-11"]
    assert c.UD_SUBSCRIPTION_DATE not in s.context.user_data
    assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in s.context.user_data


@pytest.mark.asyncio
async def test_menu_switch_invalidates_preview(scenario):
    s = scenario
    token = await _preview(s)
    common_utils.clear_user_conversation_data(s.context)
    await _action(s, "confirm", token)
    _assert_no_changes(s)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["client_message", "menu", "refresh"])
async def test_notification_failure_after_creation_does_not_report_failed_booking(scenario, failure):
    s = scenario
    if failure == "client_message":
        s.context.bot.send_message.side_effect = [BadRequest("message unavailable"), None]
    elif failure == "menu":
        s.context.bot.send_message.side_effect = [None, BadRequest("message unavailable"), None]
    else:
        s.context.job_queue.run_once.side_effect = RuntimeError("job queue unavailable")
    token = await _preview(s)
    assert await _action(s, "confirm", token) is State.CHOOSING
    assert "✅ Регулярная запись настроена" in s.context.bot.send_message.await_args.args[1]
    _assert_replaced_once(s)
    assert s.context.bot.send_message.await_args.kwargs["reply_markup"] == bot_keyboards.main_menu_keyboard(123)
    s.context.job_queue.run_once.assert_called_once()
    s.context.bot.send_message.side_effect = None
    await _action(s, "confirm", token)
    _assert_replaced_once(s)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["telegram_delivery", "outbox_ack"])
async def test_durable_notifications_failure_does_not_repeat_calendar(scenario, mocker, failure):
    s = scenario
    token = await _preview(s)
    if failure == "outbox_ack":
        mocker.patch.object(s.notifications, "acknowledge", side_effect=DatabaseOperationError("Synthetic ack failure"))
    assert await _action(s, "confirm", token) is State.CHOOSING
    _assert_replaced_once(s)
    if failure == "telegram_delivery":
        s.context.bot.send_message.side_effect = TimedOut("Synthetic delivery failure")
        await s.notifications.deliver(s.context.bot)
        s.context.bot.send_message.side_effect = None
    with s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() >= 2
    await _action(s, "confirm", token)
    _assert_replaced_once(s)



def test_recurring_picker_layout():
    dates = [(datetime.date(2030, 1, 10) + datetime.timedelta(days=i)).isoformat() for i in range(10)]
    keyboard = bot_keyboards.subscription_date_keyboard(dates)
    assert all(len(row) == 2 for row in keyboard.inline_keyboard[:4])
    times = bot_keyboards.subscription_time_keyboard([
        {"time_str": time} for time in ["13:00", "09:00", "11:00", "09:00", "12:00"]
    ])
    assert [button.text for button in times.inline_keyboard[0]] == ["09:00", "11:00", "12:00"]
    assert times.inline_keyboard[-2][0].callback_data == "sub_time:back"


def _assert_finished_with_error(s, message):
    assert s.query.edit_message_text.await_args.args[0] == message
    assert s.context.bot.send_message.await_args.kwargs["reply_markup"] == bot_keyboards.main_menu_keyboard(123)
    assert c.UD_SUBSCRIPTION_PREVIEW not in s.context.user_data
    assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in s.context.user_data
    s.context.job_queue.run_once.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "not_mapping", "missing_date", "invalid_date", "invalid_time",
    "missing_rule", "unknown_rule", "missing_slot", "no_etag", "no_start", "different_time",
])
async def test_invalid_confirmation_snapshot_never_changes_calendar_or_rule(scenario, change):
    s = scenario
    token = await _preview(s)
    preview = s.context.user_data[c.UD_SUBSCRIPTION_PREVIEW]
    if change == "not_mapping":
        s.context.user_data[c.UD_SUBSCRIPTION_PREVIEW] = ["outdated state"]
    elif change == "missing_date":
        preview.pop("date")
    elif change == "invalid_date":
        preview["date"] = "2030-02-31"
    elif change == "invalid_time":
        preview["time"] = "25:70"
    elif change == "missing_rule":
        preview.pop("previous_rule")
    elif change == "unknown_rule":
        preview["previous_rule"] = None
    elif change == "missing_slot":
        preview["slot"] = None
    elif change == "no_etag":
        preview["slot"].pop("etag")
    elif change == "no_start":
        preview["slot"].pop("start_obj")
    else:
        preview["slot"]["time_str"] = "15:00"

    assert await _action(s, "confirm", token) is State.CHOOSING

    _assert_no_changes(s)
    _assert_finished_with_error(s, texts.MSG_SUB_CONFIRM_EXPIRED)
    s.calendar.assert_not_awaited()
    s.appointments.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_profile_returns_to_menu_without_calendar_changes(scenario):
    s = scenario
    token = await _preview(s)
    s.context.user_data.pop(c.UD_NAME)

    assert await _action(s, "confirm", token) is State.CHOOSING

    _assert_no_changes(s)
    _assert_finished_with_error(s, texts.MSG_ERROR_SESSION_INFO_NOT_FOUND)
    s.calendar.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before_write", "during_write"])
async def test_booking_limit_is_checked_before_creating_new_rule(scenario, stage):
    s = scenario
    _set_rule(s.db, day=None)
    token = await _preview(s)
    s.service.check_booking_limit.side_effect = [True] if stage == "before_write" else [False, True]
    assert await _action(s, "confirm", token) is State.CHOOSING
    _assert_finished_with_error(s, texts.MSG_BOOKING_LIMIT_REACHED.format(limit=handlers.MAX_ACTIVE_BOOKINGS))
    assert handlers._subscription_snapshot(s.db, 123) == ()
    assert not s.transport.writes
    assert s.scheduler._recurring.replacements.pending(123) is None
    await _action(s, "confirm", token)
    assert not s.transport.writes


@pytest.mark.asyncio
async def test_partial_old_release_preserves_primary_new_rule_and_recovery_intent(scenario, mocker):
    s = scenario
    token = await _preview(s)
    original = handlers.gc_services.update_event

    async def fail_release(event_id, *args, **kwargs):
        if event_id == "old-auto":
            raise handlers.gc_services.CalendarWriteUncertainError("Synthetic release failure")
        return await original(event_id, *args, **kwargs)

    patched = mocker.patch.object(handlers.gc_services, "update_event", side_effect=fail_release)
    assert await _action(s, "confirm", token) is State.CHOOSING
    assert "ещё проверяется" in s.query.edit_message_text.await_args.args[0]
    assert [event_id for event_id, _ in s.transport.writes] == [s.slot["event_id"]]
    assert owned(s.transport.events["old-auto"], 123)
    assert owned(s.transport.events[s.slot["event_id"]], 123)
    assert s.scheduler._recurring.replacements.pending(123)["phase"] == "release"
    assert handlers._subscription_snapshot(s.db, 123)[1:] == (
        datetime.date.fromisoformat(s.date).weekday(), "12:00", 1, s.date, None, None,
    )
    await _action(s, "confirm", token)
    assert patched.await_count == 2
    mocker.stop(patched)
    assert (await s.scheduler._recurring.replacements.resume(123)).status == "success"
    _assert_replaced_once(s)


@pytest.mark.asyncio
async def test_claimed_primary_with_database_failure_keeps_old_rule_and_recovers_once(scenario, mocker):
    s = scenario
    token = await _preview(s)
    patched = mocker.patch.object(
        RecurringBookingRepository, "create_or_update", side_effect=DatabaseOperationError("database unavailable"),
    )
    assert await _action(s, "confirm", token) is State.CHOOSING
    assert "ещё проверяется" in s.query.edit_message_text.await_args.args[0]
    assert handlers._subscription_snapshot(s.db, 123) == s.old_rule
    assert [event_id for event_id, _ in s.transport.writes] == [s.slot["event_id"]]
    assert owned(s.transport.events["old-auto"], 123)
    assert s.scheduler._recurring.replacements.pending(123)["phase"] == "claim"
    await _action(s, "confirm", token)
    assert len(s.transport.writes) == 1
    mocker.stop(patched)
    assert (await s.scheduler._recurring.replacements.resume(123)).status == "success"
    _assert_replaced_once(s)


@pytest.mark.asyncio
@pytest.mark.parametrize("applied", [False, True])
async def test_uncertain_primary_write_keeps_rule_and_recovers_without_duplicate(scenario, mocker, applied):
    s = scenario
    token = await _preview(s)
    original = handlers.gc_services.update_event

    async def uncertain(event_id, *args, **kwargs):
        if applied:
            await original(event_id, *args, **kwargs)
        raise handlers.gc_services.CalendarWriteUncertainError("Synthetic unknown claim")

    patched = mocker.patch.object(handlers.gc_services, "update_event", side_effect=uncertain)
    assert await _action(s, "confirm", token) is State.CHOOSING
    assert "ещё проверяется" in s.query.edit_message_text.await_args.args[0]
    assert handlers._subscription_snapshot(s.db, 123) == s.old_rule
    assert s.scheduler._recurring.replacements.pending(123)["phase"] == "claim"
    assert owned(s.transport.events["old-auto"], 123)
    await _action(s, "confirm", token)
    assert patched.await_count == 1
    mocker.stop(patched)
    assert (await s.scheduler._recurring.replacements.resume(123)).status == "success"
    _assert_replaced_once(s)


@pytest.mark.asyncio
async def test_intent_database_failure_prevents_calendar_mutation(scenario, mocker):
    from sqlalchemy.orm import Session
    from sqlalchemy.exc import SQLAlchemyError

    s = scenario
    token = await _preview(s)
    patched = mocker.patch.object(Session, "commit", side_effect=SQLAlchemyError("Synthetic intent failure"))
    assert await _action(s, "confirm", token) is State.CHOOSING
    mocker.stop(patched)
    _assert_no_changes(s)
    assert s.scheduler._recurring.replacements.pending(123) is None
    _assert_finished_with_error(s, DATABASE_RECOVERY_MESSAGE)


@pytest.mark.asyncio
async def test_outbox_commit_failure_retains_completed_operation_until_retry(scenario, mocker):
    s = scenario
    token = await _preview(s)
    patched = mocker.patch.object(s.notifications, "enqueue", side_effect=DatabaseOperationError("Synthetic outbox failure"))
    assert await _action(s, "confirm", token) is State.CHOOSING
    assert "ещё проверяется" in s.query.edit_message_text.await_args.args[0]
    _assert_replaced_once(s)
    assert s.scheduler._recurring.replacements.pending(123)["phase"] == "release"
    await _action(s, "confirm", token)
    _assert_replaced_once(s)
    mocker.stop(patched)
    assert (await s.scheduler._recurring.replacements.resume(123)).status == "success"
    assert s.scheduler._recurring.replacements.pending(123) is None
    _assert_replaced_once(s)

@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["calendar", "database"])
async def test_preparation_failure_does_not_claim_that_first_booking_was_created(scenario, mocker, dependency):
    s = scenario
    token = await _preview(s)
    if dependency == "calendar":
        s.calendar.side_effect = handlers.gc_services.CalendarServiceError("calendar unavailable")
        expected = texts.MSG_CALENDAR_UNAVAILABLE
    else:
        mocker.patch.object(
            handlers, "_has_recurring_subscription",
            side_effect=DatabaseOperationError("database unavailable"),
        )
        expected = DATABASE_RECOVERY_MESSAGE

    assert await _action(s, "confirm", token) is State.CHOOSING

    _assert_no_changes(s)
    _assert_finished_with_error(s, expected)
    s.service.notify_admin_of_new_booking.assert_not_awaited()
