"""Durable booking notices with real SQLite and the offline Calendar transport."""

from types import SimpleNamespace
import pytest
from scenario_support import seed_completed_meeting
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import TimedOut

from appointment_bot import google_calendar_services as calendar
from appointment_bot.booking_presentation import booking_timezone_label
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import NotificationOutbox
from appointment_bot.notifications import NotificationService
from appointment_bot.services import AppointmentOwnershipError, BookingService


def _row(db, key):
    with db.get_session() as session:
        row = session.get(NotificationOutbox, key)
        assert row is not None
        return SimpleNamespace(
            key=row.key, status=row.status, attempts=row.attempts,
            due_at=row.due_at, text=row.text, recipient_id=row.recipient_id,
            subject_id=row.subject_id, markup_json=row.markup_json,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("subscription_id", [None, 42], ids=["manual", "recurring"])
async def test_booking_notice_survives_restart_before_handler_send(booking_scenario, subscription_id):
    scenario = booking_scenario
    event = scenario.calendar.add_slot("durable-booking")
    slot = scenario.calendar.slot(event)
    notifications = NotificationService(scenario.db)
    service = BookingService(notifications=notifications)

    assert await service.book_appointment(101, "Synthetic Client", "@synthetic", slot, subscription_id)
    key = service.booking_notification_key(slot)
    queued = _row(scenario.db, key)
    assert queued.status == "pending"
    assert (queued.recipient_id, queued.subject_id) == (settings.NOTIFY_USER_ID, 101)
    assert "Synthetic Client" in queued.text
    with scenario.db.get_session() as session:
        assert session.query(NotificationOutbox).filter_by(kind="booking").count() == 2
        assert session.query(NotificationOutbox).filter_by(kind="first_session", recipient_id=101).count() == 1
    client_key = service.booking_client_notification_key(slot)
    client_notice = _row(scenario.db, client_key)
    assert (client_notice.status, client_notice.recipient_id) == ("pending", 101)
    assert client_notice.markup_json is not None
    assert "Synthetic Client" not in client_notice.text
    assert "@synthetic" not in client_notice.text
    assert booking_timezone_label() in client_notice.text
    assert booking_timezone_label() not in queued.text  # Therapist text stays unchanged.
    if subscription_id is not None:
        assert "Создана регулярная запись" in client_notice.text
    scenario.bot.send_message.assert_not_awaited()

    db_url = str(scenario.db.engine.url)
    scenario.db.engine.dispose()
    reopened = Database(db_url)
    try:
        restarted_notifications = NotificationService(reopened)
        restarted = BookingService(notifications=restarted_notifications)
        await restarted_notifications.deliver(scenario.bot, key=key)
        assert _row(reopened, key).status == "sent"
        # Scheduler and handler paths share this call after book_appointment;
        # neither another service instance nor repeated calls recreate a notice.
        await restarted.notify_admin_of_new_booking(scenario.bot, 101, "Changed name", None, slot)
        await restarted.notify_admin_of_new_booking(scenario.bot, 101, "Synthetic Client", "@synthetic", slot)
        scenario.bot.send_message.assert_awaited_once()
        assert _row(reopened, key).text == queued.text
        await restarted_notifications.deliver(scenario.bot, key=client_key)
        assert _row(reopened, client_key).status == "sent"
        assert scenario.bot.send_message.await_count == 2
        await restarted_notifications.deliver(scenario.bot, key=client_key)
        assert scenario.bot.send_message.await_count == 2
        assert len(scenario.calendar.writes) == 1
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_confirmed_cancellation_queues_verified_event_and_deduplicates_delivery(booking_scenario):
    scenario = booking_scenario
    event = scenario.calendar.add_slot("durable-cancellation")
    await scenario.booking.book_appointment(101, "Verified Client", None, scenario.calendar.slot(event))
    selected = await calendar.get_event(event["id"])
    service = BookingService(notifications=NotificationService(scenario.db))

    with pytest.raises(AppointmentOwnershipError):
        await service.cancel_appointment_with_details(event["id"], 202, expected_etag=selected["etag"])
    with pytest.raises(calendar.CalendarConflictError):
        await service.cancel_appointment_with_details(event["id"], 101, expected_etag=event["etag"])
    with scenario.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0

    result = await service.cancel_appointment_with_details(event["id"], 101, expected_etag=selected["etag"])
    assert result.cancelled
    assert result.notification_key == service.cancellation_notification_key(event["id"], selected["etag"])
    assert result.client_notification_key == service.cancellation_client_notification_key(event["id"], selected["etag"])
    queued = _row(scenario.db, result.notification_key)
    assert queued.status == "pending"
    assert "Verified Client" in queued.text
    client_notice = _row(scenario.db, result.client_notification_key)
    assert (client_notice.status, client_notice.recipient_id) == ("pending", 101)
    assert "Verified Client" not in client_notice.text
    assert booking_timezone_label() in client_notice.text
    assert client_notice.markup_json is not None
    assert scenario.calendar.events[event["id"]]["summary"] == settings.FREE_SLOT_SUMMARY

    restarted = BookingService(notifications=NotificationService(scenario.db))
    for _ in range(2):
        await restarted.notify_admin_of_cancellation(
            scenario.bot, 101, "Unverified handler name", "unverified time",
            notification_key=result.notification_key,
        )
    scenario.bot.send_message.assert_awaited_once()
    assert _row(scenario.db, result.notification_key).text == queued.text
    await restarted.notifications.deliver(scenario.bot, key=result.client_notification_key)
    assert _row(scenario.db, result.client_notification_key).status == "sent"
    assert scenario.bot.send_message.await_count == 2
    assert len(scenario.calendar.writes) == 2


@pytest.mark.asyncio
async def test_cancel_and_rebook_same_slot_creates_distinct_notice_keys(booking_scenario):
    scenario = booking_scenario
    event = scenario.calendar.add_slot("reused-slot")
    service = BookingService(notifications=NotificationService(scenario.db))
    first_slot = scenario.calendar.slot(event)
    assert await service.book_appointment(101, "Synthetic Client", None, first_slot)
    first_key = service.booking_notification_key(first_slot)
    cancelled = await service.cancel_appointment_with_details(event["id"], 101)
    second_slot = scenario.calendar.slot(await calendar.get_event(event["id"]))
    assert await service.book_appointment(101, "Synthetic Client", None, second_slot)
    second_key = service.booking_notification_key(second_slot)

    assert len({first_key, cancelled.notification_key, second_key}) == 3
    with scenario.db.get_session() as session:
        assert {row.key for row in session.query(NotificationOutbox).filter_by(kind="booking").all()} == {
            first_key, second_key,
            service.booking_client_notification_key(first_slot),
            service.booking_client_notification_key(second_slot),
        }
        assert {row.key for row in session.query(NotificationOutbox).filter_by(kind="cancellation").all()} == {
            cancelled.notification_key,
            cancelled.client_notification_key,
        }
        assert session.query(NotificationOutbox).filter_by(kind="first_session", recipient_id=101).count() == 1
    assert len(scenario.calendar.writes) == 3


@pytest.mark.asyncio
async def test_failed_delivery_retries_after_restart_without_rebooking(booking_scenario):
    scenario = booking_scenario
    event = scenario.calendar.add_slot("retry-notice")
    slot = scenario.calendar.slot(event)
    now = [1000.0]
    notifications = NotificationService(scenario.db, clock=lambda: now[0])
    service = BookingService(notifications=notifications)
    assert await service.book_appointment(101, "Synthetic Client", None, slot)
    key = service.booking_notification_key(slot)
    scenario.bot.send_message.side_effect = TimedOut("SENSITIVE_TELEGRAM_RESPONSE")

    await service.notify_admin_of_new_booking(scenario.bot, 101, "Synthetic Client", None, slot)
    failed_attempt = _row(scenario.db, key)
    assert failed_attempt.status == "pending"
    assert failed_attempt.attempts == 1
    assert len(scenario.calendar.writes) == 1
    assert scenario.calendar.events[event["id"]]["extendedProperties"]["private"]["telegram_chat_id"] == "101"

    now[0] = failed_attempt.due_at + 1
    scenario.bot.send_message.side_effect = None
    restarted_notifications = NotificationService(scenario.db, clock=lambda: now[0])
    await restarted_notifications.deliver(scenario.bot, key=key)
    assert _row(scenario.db, key).status == "sent"
    await BookingService(notifications=restarted_notifications).notify_admin_of_new_booking(
        scenario.bot, 101, "Synthetic Client", None, slot,
    )
    assert scenario.bot.send_message.await_count == 2
    assert len(scenario.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["booking", "cancellation"])
async def test_queue_failure_after_calendar_success_does_not_invite_repeating_write(
    booking_scenario, monkeypatch, caplog, operation,
):
    scenario = booking_scenario
    event = scenario.calendar.add_slot("queue-failure")
    slot = scenario.calendar.slot(event)
    if operation == "cancellation":
        await scenario.booking.book_appointment(101, "Synthetic Client", None, slot)
    notifications = NotificationService(scenario.db)
    service = BookingService(notifications=notifications)

    def fail_enqueue(*args, **kwargs):
        raise SQLAlchemyError("SENSITIVE_QUEUE_CONTENT")

    monkeypatch.setattr(notifications, "enqueue", fail_enqueue)
    if operation == "booking":
        assert await service.book_appointment(101, "Synthetic Client", None, slot)
        assert len(scenario.calendar.writes) == 1
    else:
        result = await service.cancel_appointment_with_details(event["id"], 101)
        assert result.cancelled
        assert result.notification_key is None
        assert result.client_notification_key is None
        assert len(scenario.calendar.writes) == 2
    assert f"notification_enqueue_failed operation={operation} error_type=SQLAlchemyError" in caplog.text
    assert "SENSITIVE_QUEUE_CONTENT" not in caplog.text


@pytest.mark.asyncio
async def test_bulk_cancellation_returns_only_confirmed_operation_notice_keys(booking_scenario):
    seed_completed_meeting(booking_scenario)
    scenario = booking_scenario
    for event_id, chat_id, day in [("one", 101, 2), ("two", 101, 3), ("other", 202, 4)]:
        event = scenario.calendar.add_slot(event_id, days=day)
        await scenario.booking.book_appointment(chat_id, "Synthetic Client", None, scenario.calendar.slot(event))
    service = BookingService(notifications=NotificationService(scenario.db))
    result = await service.cancel_appointments(["one", "two", "missing", "other"], 101)
    assert (result.requested, result.cancelled, result.already_absent, result.failed) == (4, 2, 1, 1)
    assert len(set(result.notification_keys)) == 2
    assert len(set(result.client_notification_keys)) == 2
    with scenario.db.get_session() as session:
        assert {row.key for row in session.query(NotificationOutbox).all()} == (
            set(result.notification_keys) | set(result.client_notification_keys)
        )


@pytest.mark.asyncio
async def test_keyless_cancellation_followup_does_not_deliver_other_subjects(booking_scenario):
    scenario = booking_scenario
    notifications = NotificationService(scenario.db)
    notifications.enqueue("unrelated", settings.NOTIFY_USER_ID, "Other synthetic client", subject_id=202)
    service = BookingService(notifications=notifications)
    await service.notify_admin_of_cancellation(scenario.bot, 101, "Synthetic Client", "synthetic time")
    scenario.bot.send_message.assert_not_awaited()
    assert _row(scenario.db, "unrelated").status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("older_operation", ["booking", "cancellation"])
async def test_older_retry_after_newer_ui_confirmation_is_explicitly_historical(
    booking_scenario, older_operation,
):
    scenario = booking_scenario
    now = [1000.0]
    notifications = NotificationService(scenario.db, clock=lambda: now[0])
    service = BookingService(notifications=notifications)
    event = scenario.calendar.add_slot("changed-before-retry")
    slot = scenario.calendar.slot(event)
    await service.book_appointment(101, "Synthetic Client", None, slot)
    older_key = service.booking_client_notification_key(slot)
    if older_operation == "cancellation":
        assert notifications.acknowledge(older_key)
        cancelled = await service.cancel_appointment_with_details(event["id"], 101)
        older_key = cancelled.client_notification_key

    scenario.bot.send_message.side_effect = TimedOut("Synthetic delivery failure")
    await notifications.deliver(scenario.bot, key=older_key)
    deferred = _row(scenario.db, older_key)
    assert deferred.status == "pending"

    if older_operation == "booking":
        cancelled = await service.cancel_appointment_with_details(event["id"], 101)
        newer_key = cancelled.client_notification_key
        assert scenario.calendar.events[event["id"]]["summary"] == settings.FREE_SLOT_SUMMARY
    else:
        new_slot = scenario.calendar.slot(await calendar.get_event(event["id"]))
        await service.book_appointment(101, "Synthetic Client", None, new_slot)
        newer_key = service.booking_client_notification_key(new_slot)
        assert scenario.calendar.events[event["id"]]["extendedProperties"]["private"]["telegram_chat_id"] == "101"
    # The newer result was already shown through a successful UI edit. Its ack
    # does not supersede the older event, which is still due to be retried.
    assert notifications.acknowledge(newer_key)
    now[0] = deferred.due_at + 1
    scenario.bot.send_message.side_effect = None
    await notifications.deliver(scenario.bot, key=older_key)

    assert _row(scenario.db, older_key).status == "sent"
    assert _row(scenario.db, newer_key).status == "sent"
    delivered = scenario.bot.send_message.await_args.kwargs["text"]
    assert ("запись была создана" if older_operation == "booking" else "была отменена") in delivered
    assert "уведомление могло прийти с задержкой" in delivered
    assert "актуальные встречи в разделе «Мои записи»" in delivered
    assert "✅ Вы записаны!" not in delivered
