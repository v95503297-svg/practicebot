"""A cancelled Calendar snapshot must not produce a later reminder."""

import asyncio
import datetime as dt
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import google_calendar_services as calendar
from appointment_bot.client_admin import ClientDeletionBusyError
from appointment_bot.client_archive import ClientArchiveService
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import Client, SentReminder
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from appointment_bot import scheduler_reminders


@pytest.fixture
def delivery(booking_scenario, monkeypatch):
    s = booking_scenario
    start = dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(hours=2)
    for client_id in (101, 202):
        s.calendar.add_slot(f"meeting-{client_id}")
        event = s.calendar.events[f"meeting-{client_id}"]
        event.update(
            summary=f"Клиент записан (Synthetic {client_id})",
            start={"dateTime": start.isoformat()},
            end={"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
            extendedProperties={"private": {"telegram_chat_id": str(client_id)}},
        )
    s.scheduler = SchedulerService(s.db, s.booking)
    s.batch = AsyncMock(wraps=calendar.get_user_appointments_batch)
    monkeypatch.setattr(calendar, "get_user_appointments_batch", s.batch)
    return s


def _sent(s):
    with s.db.get_session() as session:
        return set(session.query(SentReminder.event_id, SentReminder.chat_id).all())


async def _cancel(s, action):
    event = deepcopy(s.calendar.events["meeting-202"])
    if action == "scheduler":
        assert await s.scheduler.cancel_appointment(event["id"], 202, expected_etag=event["etag"])
    elif action == "single":
        assert await s.booking.cancel_appointment_with_details(event["id"], 202)
    elif action == "bulk":
        assert (await s.booking.cancel_appointments([event["id"]], 202)).cancelled == 1
    elif action == "all":
        assert await s.booking.cancel_all_user_appointments(202) == 1
    else:
        with s.db.get_session() as session:
            client = session.get(Client, 202)
            expected = {key: getattr(client, key) for key in (
                "chat_id", "name", "telegram_contact", "reminder_hours",
            )}
        result = await s.scheduler.admin_cancel_appointment(1001, 202, expected, event)
        assert result["cancelled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["scheduler", "single", "bulk", "all", "admin"])
async def test_cancelled_client_is_skipped_but_next_fresh_batch_can_send(delivery, action):
    s = delivery
    # Remind early enough that a client may still legally cancel and rebook
    # the same interval; ordinary booking requires at least fourteen hours.
    start = dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(hours=20)
    with s.db.get_session() as session:
        for client_id in (101, 202):
            session.get(Client, client_id).reminder_hours = 24
            s.calendar.events[f"meeting-{client_id}"].update(
                start={"dateTime": start.isoformat()},
                end={"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
            )
        session.commit()

    async def cancel_during_other_delivery(**kwargs):
        assert kwargs["chat_id"] == 101
        await _cancel(s, action)

    s.bot.send_message.side_effect = cancel_during_other_delivery
    await s.scheduler.check_and_send_reminders(s.context)

    s.bot.send_message.assert_awaited_once()
    assert s.calendar.events["meeting-202"]["summary"] == settings.FREE_SLOT_SUMMARY
    assert _sent(s) == {("meeting-101", 101)}
    assert not s.booking._appointment_change_observers
    s.batch.assert_awaited_once()

    # Rebooking creates a fresh Calendar version. Invalidation was scoped to
    # the old batch and must not permanently disable this client's reminders.
    await s.booking.book_appointment(202, "Synthetic", None, s.calendar.slot("meeting-202"))
    s.bot.send_message.reset_mock(side_effect=True)
    await s.scheduler.check_and_send_reminders(s.context)

    assert s.bot.send_message.await_args.kwargs["chat_id"] == 202
    s.bot.send_message.assert_awaited_once()
    assert _sent(s) == {("meeting-101", 101), ("meeting-202", 202)}
    assert s.batch.await_count == 2
    assert not s.booking._appointment_change_observers


@pytest.mark.asyncio
async def test_cancellation_during_calendar_read_invalidates_captured_batch(delivery):
    s = delivery
    original = s.batch._mock_wraps

    async def stale_batch(*args, **kwargs):
        appointments = await original(*args, **kwargs)
        await _cancel(s, "single")
        return appointments

    s.batch.side_effect = stale_batch
    await s.scheduler.check_and_send_reminders(s.context)

    assert [call.kwargs["chat_id"] for call in s.bot.send_message.await_args_list] == [101]
    assert _sent(s) == {("meeting-101", 101)}
    assert not s.booking._appointment_change_observers


@pytest.mark.asyncio
async def test_cancellation_does_not_delay_other_clients_later_in_batch(delivery):
    s = delivery
    with s.db.get_session() as session:
        session.add(Client(chat_id=303, name="Synthetic third client", reminder_hours=3))
        session.commit()
    s.calendar.add_slot("meeting-303")
    s.calendar.events["meeting-303"].update(
        summary="Клиент записан (Synthetic third client)",
        start=deepcopy(s.calendar.events["meeting-101"]["start"]),
        end=deepcopy(s.calendar.events["meeting-101"]["end"]),
        extendedProperties={"private": {"telegram_chat_id": "303"}},
    )

    async def cancel_during_first_delivery(**kwargs):
        if kwargs["chat_id"] == 101:
            await _cancel(s, "single")

    s.bot.send_message.side_effect = cancel_during_first_delivery
    await s.scheduler.check_and_send_reminders(s.context)
    assert [call.kwargs["chat_id"] for call in s.bot.send_message.await_args_list] == [101, 303]
    assert _sent(s) == {("meeting-101", 101), ("meeting-303", 303)}
    s.batch.assert_awaited_once()


@pytest.mark.asyncio
async def test_inflight_cancellation_finishes_before_client_reminder_check(delivery):
    s = delivery
    write_entered, release_write = asyncio.Event(), asyncio.Event()
    cancellation = None

    async def before_write(event_id, body):
        write_entered.set()
        await release_write.wait()

    async def cancel_during_other_delivery(**kwargs):
        nonlocal cancellation
        assert kwargs["chat_id"] == 101
        cancellation = asyncio.create_task(_cancel(s, "single"))
        await write_entered.wait()

    s.calendar.before_write = before_write
    s.bot.send_message.side_effect = cancel_during_other_delivery
    scan = asyncio.create_task(s.scheduler.check_and_send_reminders(s.context))
    try:
        await asyncio.wait_for(write_entered.wait(), 2)
        await asyncio.sleep(0)
        assert not scan.done()
        assert s.booking._get_user_operation_lock(202).locked()
        assert s.bot.send_message.await_count == 1
    finally:
        release_write.set()
        await asyncio.wait_for(scan, 2)
        if cancellation is not None:
            await asyncio.wait_for(cancellation, 2)
    assert _sent(s) == {("meeting-101", 101)}
    assert not s.booking._appointment_change_observers


@pytest.mark.asyncio
async def test_rejected_cancel_does_not_suppress_valid_reminder(delivery):
    s = delivery

    async def reject_during_delivery(**kwargs):
        if kwargs["chat_id"] == 101:
            with pytest.raises(calendar.CalendarConflictError):
                await s.booking.cancel_appointment_with_details("meeting-202", 202, expected_etag="stale")

    s.bot.send_message.side_effect = reject_during_delivery
    await s.scheduler.check_and_send_reminders(s.context)
    assert [call.kwargs["chat_id"] for call in s.bot.send_message.await_args_list] == [101, 202]
    assert not s.calendar.writes


@pytest.mark.asyncio
async def test_archive_preserves_reminders_and_move_keeps_exclusive_guard(delivery):
    s = delivery
    target = s.calendar.add_slot("move-target", days=3)
    source = deepcopy(s.calendar.events["meeting-202"])

    async def organize_during_delivery(**kwargs):
        if kwargs["chat_id"] != 101:
            return
        archive = ClientArchiveService(s.db)
        archive.set_archived(1001, archive.snapshot(1001, 202), True)
        with pytest.raises(ClientDeletionBusyError):
            await s.scheduler.reschedule_appointment(202, source, s.calendar.slot(target))

    s.bot.send_message.side_effect = organize_during_delivery
    await s.scheduler.check_and_send_reminders(s.context)
    assert [call.kwargs["chat_id"] for call in s.bot.send_message.await_args_list] == [101, 202]
    assert not s.calendar.writes
    assert not s.booking._appointment_change_observers


@pytest.mark.asyncio
async def test_failed_calendar_scan_releases_invalidation_observer(delivery):
    s = delivery
    s.batch.side_effect = calendar.CalendarServiceError("Synthetic unavailable calendar")
    await s.scheduler.check_and_send_reminders(s.context)
    assert not s.booking._appointment_change_observers
    s.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("partial_failure", [False, True])
async def test_direct_pause_release_invalidates_batch_even_after_partial_failure(delivery, retry, partial_failure):
    s = delivery

    async def release_directly(*args):
        event = deepcopy(s.calendar.events["meeting-202"])
        await calendar.update_event(event["id"], {
            "summary": settings.FREE_SLOT_SUMMARY, "start": event["start"], "end": event["end"],
        }, event["etag"])
        if partial_failure:
            raise calendar.CalendarServiceError("Synthetic later pause failure")
        return {"cancelled": 1}

    method = "retry" if retry else "apply"
    setattr(s.scheduler.pauses, method, AsyncMock(side_effect=release_directly))

    async def pause_during_delivery(**kwargs):
        assert kwargs["chat_id"] == 101
        run = s.scheduler.retry_recurring_pause if retry else s.scheduler.apply_recurring_pause
        if partial_failure:
            with pytest.raises(calendar.CalendarServiceError):
                await run(202, "synthetic")
        else:
            assert (await run(202, "synthetic"))["cancelled"] == 1

    s.bot.send_message.side_effect = pause_during_delivery
    await s.scheduler.check_and_send_reminders(s.context)
    s.bot.send_message.assert_awaited_once()
    assert _sent(s) == {("meeting-101", 101)}
    assert not s.booking._appointment_change_observers


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,reminder_hours", [
    ("ordinary", 24), ("recurring", 24), ("admin", 24), ("admin", 0.25),
], ids=["ordinary", "recurring", "admin", "admin-fractional"])
@pytest.mark.parametrize("days_later", [0, 7])
async def test_new_booking_of_reused_event_gets_fresh_reminder_cycle(
    delivery, monkeypatch, kind, reminder_hours, days_later,
):
    s = delivery
    s.booking = BookingService(db=s.db)
    s.scheduler = SchedulerService(s.db, s.booking)
    now = dt.datetime.now(DEFAULT_TIMEZONE)
    # A 24h reminder can precede an ordinary same-slot rebooking; a 15min
    # reminder can precede only an administrator's same-slot rebooking.
    lead = dt.timedelta(hours=reminder_hours) - dt.timedelta(minutes=5)
    start = now + lead
    event = s.calendar.events["meeting-202"]
    event.update(start={"dateTime": start.isoformat()}, end={"dateTime": (start + dt.timedelta(hours=1)).isoformat()})
    with s.db.get_session() as session:
        session.get(Client, 202).reminder_hours = reminder_hours
        # Unrelated receipts must survive this client's new booking.
        session.add_all([
            SentReminder(event_id="other-event", chat_id=202, reminder_hours=0.25),
            SentReminder(event_id="meeting-202", chat_id=101, reminder_hours=3),
        ])
        session.commit()
    s.batch.side_effect = lambda *args, **kw: {202: [deepcopy(s.calendar.events["meeting-202"])]}
    await s.scheduler.check_and_send_reminders(s.context)
    s.bot.send_message.assert_awaited_once()
    assert ("meeting-202", 202) in _sent(s)

    await _cancel(s, "single")
    # Cancellation alone must not reinterpret an already delivered reminder.
    assert ("meeting-202", 202) in _sent(s)
    moved = deepcopy(s.calendar.events["meeting-202"])
    new_start = start + dt.timedelta(days=days_later)
    moved.update(start={"dateTime": new_start.isoformat()}, end={"dateTime": (new_start + dt.timedelta(hours=1)).isoformat()})
    await calendar.update_event(moved["id"], moved, moved["etag"])
    slot = s.calendar.slot("meeting-202")
    with s.booking.watch_appointment_changes() as changed:
        if kind == "admin":
            async with s.booking._get_user_operation_lock(202):
                assert await s.booking._book_appointment_unlocked(202, "Synthetic", None, slot, booked_by_admin=1001)
        else:
            assert await s.booking.book_appointment(202, "Synthetic", None, slot,
                                                   recurring_subscription_id=7 if kind == "recurring" else None)
        assert changed == {202}
    assert _sent(s) == {("other-event", 202), ("meeting-202", 101)}

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return (new_start - lead).astimezone(tz)

    monkeypatch.setattr(scheduler_reminders, "datetime", SimpleNamespace(datetime=Clock))
    s.bot.send_message.reset_mock()
    # New service instances read durable receipts; a restart must not duplicate.
    for _ in range(2):
        restarted = SchedulerService(s.db, BookingService(db=s.db))
        await restarted.check_and_send_reminders(s.context)
    s.bot.send_message.assert_awaited_once()
    assert s.bot.send_message.await_args.kwargs["chat_id"] == 202
    assert _sent(s) == {("other-event", 202), ("meeting-202", 101), ("meeting-202", 202)}


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [calendar.CalendarConflictError, calendar.CalendarServiceError,
                                        calendar.CalendarWriteUncertainError])
async def test_unconfirmed_new_booking_preserves_reminder_receipts(delivery, monkeypatch, error_type):
    seed_completed_meeting(delivery, 202)
    s = delivery
    s.booking = BookingService(db=s.db)
    start = dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(hours=20)
    s.calendar.events["meeting-202"].update(
        start={"dateTime": start.isoformat()},
        end={"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
    )
    with s.db.get_session() as session:
        session.add(SentReminder(event_id="meeting-202", chat_id=202, reminder_hours=0.25))
        session.commit()
    monkeypatch.setattr(calendar, "update_event", AsyncMock(side_effect=error_type("Synthetic failure")))
    with s.booking.watch_appointment_changes() as changed:
        with pytest.raises(error_type):
            await s.booking.book_appointment(202, "Synthetic", None, s.calendar.slot("meeting-202"))
        assert not changed
    assert _sent(s) == {("meeting-202", 202)}


@pytest.mark.asyncio
async def test_calendar_cosmetic_change_does_not_duplicate_a_reminder(delivery):
    s = delivery
    await s.scheduler.check_and_send_reminders(s.context)
    assert s.bot.send_message.await_count == 2
    changed = deepcopy(s.calendar.events["meeting-202"])
    changed["colorId"] = "4"
    await calendar.update_event(changed["id"], changed, changed["etag"])
    s.bot.send_message.reset_mock()
    await SchedulerService(s.db, s.booking).check_and_send_reminders(s.context)
    s.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_receipt_reset_database_error_does_not_report_confirmed_booking_as_failed(delivery, caplog):
    seed_completed_meeting(delivery, 202)
    from sqlalchemy import event as sql_event
    from sqlalchemy.exc import OperationalError

    s = delivery
    booking = BookingService(db=s.db)
    start = dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(hours=20)
    s.calendar.events["meeting-202"].update(
        start={"dateTime": start.isoformat()},
        end={"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
    )
    def fail_receipt_delete(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("DELETE FROM sent_reminders"):
            raise OperationalError(statement, parameters, "Synthetic private DB error")

    sql_event.listen(s.db.engine, "before_cursor_execute", fail_receipt_delete)
    try:
        assert await booking.book_appointment(202, "Synthetic", None, s.calendar.slot("meeting-202"))
    finally:
        sql_event.remove(s.db.engine, "before_cursor_execute", fail_receipt_delete)
    assert len(s.calendar.writes) == 1
    assert "booking_reminders_reset_failed error_type=OperationalError" in caplog.text
    assert "Synthetic private DB error" not in caplog.text
