"""Offline Calendar/SQLite lifecycles across a lost notification-delivery process.

Business services and persistence are real; booking_scenario supplies synthetic
Calendar HTTP responses and forbids real network/credentials. Telegram delivery
is an AsyncMock. Reopening SQLite models lost process-local state, not a power
failure or Telegram's ambiguous send/ack window (which cannot be exactly-once).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import NetworkError

from appointment_bot import bot_keyboards
from appointment_bot.booking_presentation import booking_timezone_label
from appointment_bot import google_calendar_services as calendar
from appointment_bot.client_admin import ClientAdminRepository
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import Client, NotificationOutbox
from appointment_bot.notifications import NotificationService
from appointment_bot.rescheduling import RescheduleResult, RescheduleService
from appointment_bot.scheduler import SchedulerService


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "pending", "unchanged", "review"])
async def test_legacy_client_transfer_notice_labels_only_confirmed_clock_values(monkeypatch, status):
    from appointment_bot.reschedule_notifications import notify_reschedule

    monkeypatch.setattr(settings, "NOTIFY_USER_ID", None)
    bot = SimpleNamespace(send_message=AsyncMock())
    result = RescheduleResult(status, "10.01.2030 в 12:00", "11.01.2030 в 13:00")
    assert await notify_reschedule(bot, 101, result, include_client=True)
    text = bot.send_message.await_args.args[1]
    assert text == result.message + ("\n\n" + booking_timezone_label() if status == "success" else "")
    bot.send_message.assert_awaited_once()


def _rows(db):
    with db.get_session() as session:
        return {
            row.key: {
                "recipient": row.recipient_id,
                "subject": row.subject_id,
                "status": row.status,
                "attempts": row.attempts,
                "due_at": row.due_at,
                "text": row.text,
                "markup_json": row.markup_json,
            }
            for row in session.query(NotificationOutbox).all()
        }


async def _book_source(scenario):
    original = scenario.calendar.add_slot("original", days=2)
    destination = scenario.calendar.add_slot("destination", days=3)
    await scenario.booking.book_appointment(
        101, "Scenario Client One", None, scenario.calendar.slot(original),
    )
    return await calendar.get_event("original"), scenario.calendar.slot(destination)


async def _assert_calendar_settled(scenario):
    assert {event["id"] for event in await calendar.get_raw_user_appointments(101)} == {"destination"}
    assert [event_id for event_id, _ in scenario.calendar.writes] == ["original", "destination", "original"]


def _assert_delivered_pair(bot, result):
    messages = {call.kwargs["chat_id"]: call.kwargs for call in bot.send_message.await_args_list}
    assert bot.send_message.await_count == 2
    assert set(messages) == {101, 777}
    assert messages[101]["text"] == result.message + ("\n\n" + booking_timezone_label() if result.status == "success" else "")
    # PTB's inherited de_json keeps reply-keyboard buttons as dicts rather than
    # KeyboardButton instances. Compare the full Bot API payload, including
    # persistence/resize flags, not the unequal in-memory representations.
    assert messages[101]["reply_markup"].to_dict() == bot_keyboards.main_menu_keyboard(101).to_dict()
    assert result.old in messages[777]["text"]
    assert result.new in messages[777]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_delivery_fails", [False, True], ids=["before-delivery", "retry-after-restart"])
async def test_completed_move_outlives_delivery_process_without_losing_either_notice(
    booking_scenario, monkeypatch, first_delivery_fails,
):
    scenario = booking_scenario
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", 777)
    now = [1_800_000_000]
    notifications = NotificationService(scenario.db, clock=lambda: now[0])
    service = RescheduleService(scenario.db, notifications=notifications)
    source, target = await _book_source(scenario)

    result = await service.start(101, source, target)

    assert result.status == "success"
    assert service.pending(101) is None
    scenario.bot.send_message.assert_not_awaited()
    await _assert_calendar_settled(scenario)
    queued = _rows(scenario.db)
    assert len(queued) == 2
    assert {row["recipient"] for row in queued.values()} == {101, 777}
    assert {row["subject"] for row in queued.values()} == {101}
    assert {row["status"] for row in queued.values()} == {"pending"}
    assert all(key.startswith(result.notification_key + ":") for key in queued)

    if first_delivery_fails:
        scenario.bot.send_message.side_effect = NetworkError("Synthetic Telegram transport failure")
        assert await notifications.deliver(scenario.bot) == dict(sent=0, retry=2, failed=0, suppressed=0)
        queued = _rows(scenario.db)
        assert {row["attempts"] for row in queued.values()} == {1}
        assert {row["due_at"] for row in queued.values()} == {now[0] + 30}

    # Do not call notify_reschedule: the process disappears after _finish commits.
    # The new worker must find both notices without the returned in-memory result.
    database_url = str(scenario.db.engine.url)
    scenario.db.engine.dispose()
    reopened = Database(database_url)
    try:
        recovered = NotificationService(reopened, clock=lambda: now[0])
        delivered_bot = SimpleNamespace(send_message=AsyncMock())
        assert _rows(reopened) == queued
        if first_delivery_fails:
            assert await recovered.deliver(delivered_bot) == dict(sent=0, retry=0, failed=0, suppressed=0)
            delivered_bot.send_message.assert_not_awaited()
            now[0] += 30

        assert await recovered.deliver(delivered_bot) == dict(sent=2, retry=0, failed=0, suppressed=0)
        _assert_delivered_pair(delivered_bot, result)
        finished = _rows(reopened)
        assert set(finished) == set(queued)
        assert {row["status"] for row in finished.values()} == {"sent"}
        assert {row["attempts"] for row in finished.values()} == {2 if first_delivery_fails else 1}

        # A repeated worker tick has no new intent and must not duplicate a send.
        assert await recovered.deliver(delivered_bot) == dict(sent=0, retry=0, failed=0, suppressed=0)
        assert delivered_bot.send_message.await_count == 2
        assert await RescheduleService(reopened, notifications=recovered).resume(101) is None
        await _assert_calendar_settled(scenario)
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_outbox_failure_rolls_back_finish_and_resume_does_not_rewrite_calendar(
    booking_scenario, monkeypatch,
):
    scenario = booking_scenario
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", 777)
    notifications = NotificationService(scenario.db)
    service = RescheduleService(scenario.db, notifications=notifications)
    source, target = await _book_source(scenario)
    enqueue = notifications.enqueue
    enqueues = []

    def fail_after_both_inserts(*args, **kwargs):
        # Insert actual rows into the caller's transaction, then simulate a DB
        # error before _finish can commit. This tests atomicity, not a mocked
        # service returning success without writing anything.
        assert kwargs.get("session") is not None
        key = enqueue(*args, **kwargs)
        enqueues.append(key)
        if len(enqueues) == 2:
            raise SQLAlchemyError("Synthetic failure before reschedule finish commit")
        return key

    monkeypatch.setattr(notifications, "enqueue", fail_after_both_inserts)
    with pytest.raises(SQLAlchemyError, match="Synthetic failure"):
        await service.start(101, source, target)

    assert len(enqueues) == 2
    assert _rows(scenario.db) == {}
    intent = service.pending(101)
    assert intent is not None and intent["phase"] == "release"
    await _assert_calendar_settled(scenario)
    scenario.bot.send_message.assert_not_awaited()

    database_url = str(scenario.db.engine.url)
    scenario.db.engine.dispose()
    reopened = Database(database_url)
    try:
        recovered_notifications = NotificationService(reopened)
        recovered = RescheduleService(reopened, notifications=recovered_notifications)
        result = await recovered.resume(101)
        assert result.status == "success"
        assert result.notification_key == f"reschedule:{intent['operation']}:success"
        assert recovered.pending(101) is None
        assert set(_rows(reopened)) == set(enqueues)
        await _assert_calendar_settled(scenario)

        assert await recovered_notifications.deliver(scenario.bot) == dict(sent=2, retry=0, failed=0, suppressed=0)
        _assert_delivered_pair(scenario.bot, result)
        assert await recovered.resume(101) is None
        assert await recovered_notifications.deliver(scenario.bot) == dict(sent=0, retry=0, failed=0, suppressed=0)
        assert scenario.bot.send_message.await_count == 2
        await _assert_calendar_settled(scenario)
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_profile_deletion_removes_queued_move_notices_before_next_worker(
    booking_scenario, monkeypatch,
):
    scenario = booking_scenario
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", 777)
    notifications = NotificationService(scenario.db)
    source, target = await _book_source(scenario)
    result = await RescheduleService(scenario.db, notifications=notifications).start(101, source, target)
    assert result.status == "success"
    assert {row["recipient"] for row in _rows(scenario.db).values()} == {101, 777}

    # Exercise the production repository's atomic profile-delete boundary. Its
    # backup/confirmation UI is covered elsewhere; only synthetic local data is
    # removed here. The calendar booking is intentionally outside this deletion.
    with scenario.db.get_session() as session:
        snapshot = ClientAdminRepository(session).snapshot(101)
    with scenario.db.get_session() as session:
        assert ClientAdminRepository(session).delete_confirmed(snapshot) == (101,)
    with scenario.db.get_session() as session:
        assert session.get(Client, 101) is None
        assert session.get(Client, 202) is not None
    assert _rows(scenario.db) == {}

    database_url = str(scenario.db.engine.url)
    scenario.db.engine.dispose()
    reopened = Database(database_url)
    try:
        assert _rows(reopened) == {}
        assert await NotificationService(reopened).deliver(scenario.bot) == dict(sent=0, retry=0, failed=0, suppressed=0)
        scenario.bot.send_message.assert_not_awaited()
        await _assert_calendar_settled(scenario)
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_ui_ack_failure_after_completed_move_does_not_report_unfinished_transfer(
    booking_scenario, monkeypatch, caplog,
):
    from appointment_bot.handlers import reschedule_handlers as ui
    from appointment_bot.handlers.states import State
    from test_booking_scenarios import button, dialog, update

    scenario = booking_scenario
    notifications = NotificationService(scenario.db)
    scheduler = SchedulerService(scenario.db, scenario.booking, notifications=notifications)
    await _book_source(scenario)
    context = dialog(scenario, scheduler=scheduler)
    context.bot_data["notifications"] = notifications
    request = update(callback="appointments:move")
    assert await ui.begin_reschedule(request, context) is State.RESCHEDULING
    for _ in range(3):
        request.callback_query.data = button(request.callback_query.edit_message_text, "move:pick_0:")
        assert await ui.handle_reschedule(request, context) is State.RESCHEDULING

    failed_acks = []

    def fail_local_ack(key):
        # The real transfer transaction and Telegram confirmation edit have
        # already succeeded; only its local delivery acknowledgement fails.
        assert scheduler.rescheduling.pending(101) is None
        assert "✅ Встреча перенесена" in request.callback_query.edit_message_text.await_args.args[0]
        failed_acks.append(key)
        raise SQLAlchemyError("SENSITIVE_ACK_CONTENT")

    monkeypatch.setattr(notifications, "acknowledge", fail_local_ack)
    request.callback_query.data = button(request.callback_query.edit_message_text, "move:confirm:")
    assert await ui.handle_reschedule(request, context) is State.CHOOSING
    assert len(failed_acks) == 1
    await _assert_calendar_settled(scenario)
    assert scheduler.rescheduling.pending(101) is None
    rows = _rows(scenario.db)
    assert rows[failed_acks[0]]["status"] == "pending"
    assert {row["status"] for row in rows.values()} == {"pending", "sent"}
    messages = [call.args[0] for call in request.callback_query.edit_message_text.await_args_list]
    messages.extend(
        call.kwargs.get("text", call.args[1] if len(call.args) > 1 else "")
        for call in scenario.bot.send_message.await_args_list
    )
    assert not any("Не удалось завершить проверку переноса" in text for text in messages)
    assert "SENSITIVE_ACK_CONTENT" not in caplog.text

    # Recovery only delivers the retained notice; there is no Calendar intent
    # left to replay merely because the acknowledgement failed.
    assert (await notifications.deliver(scenario.bot))["sent"] == 1
    assert {row["status"] for row in _rows(scenario.db).values()} == {"sent"}
    await _assert_calendar_settled(scenario)
