"""Recurring problem alerts persist each recipient before marking the date."""

import datetime as dt
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, TimedOut

from appointment_bot import scheduler_recurring as recurring
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database_models import Client, NotificationOutbox, RecurringBookingNotice
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from scenario_support import _clone_scenario_database


@pytest.fixture
def notices(tmp_path, migrated_scenario_template, monkeypatch):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "recurring-notices.sqlite3")
    monkeypatch.setattr(recurring.settings, "NOTIFY_USER_ID", 1001)
    target = dt.datetime.now(DEFAULT_TIMEZONE).date() + dt.timedelta(days=2)
    with db.get_session() as session:
        session.add(Client(chat_id=101, name="Synthetic client", reminder_hours=0))
        session.commit()
        RecurringBookingRepository(session).create_or_update(101, target.weekday(), "12:00")
        rule = RecurringBookingRepository(session).get_candidates()[0]
    clock = SimpleNamespace(now=1_700_000_000)

    def restart():
        outbox = NotificationService(db, clock=lambda: clock.now)
        booking = BookingService(outbox, db=db)
        return SchedulerService(db, booking, notifications=outbox)

    bot = SimpleNamespace(send_message=AsyncMock())
    case = SimpleNamespace(db=db, clock=clock, target=target, rule=rule, restart=restart,
                           scheduler=restart(), bot=bot, context=SimpleNamespace(bot=bot))
    yield case
    db.engine.dispose()


async def _problem(case):
    await case.scheduler._recurring._notify_recurring_problem(
        case.context, case.rule, case.target, "Synthetic unavailable slot", "slot unavailable",
    )


def _rows(case):
    with case.db.get_session() as session:
        return {row.key: (row.recipient_id, row.status, row.attempts)
                for row in session.query(NotificationOutbox).all()}


def _marker_count(case):
    with case.db.get_session() as session:
        return session.query(RecurringBookingNotice).count()


@pytest.mark.asyncio
async def test_application_container_wires_problem_notices_to_the_delivery_job(notices):
    from appointment_bot.containers import Container

    case = notices
    container = Container()
    with ExitStack() as overrides:
        overrides.enter_context(container.db.override(case.db))
        overrides.enter_context(container.notifications.override(case.scheduler.notifications))
        for provider in ("backup_service", "health_monitor", "remote_backup_storage",
                         "remote_backup_status", "waitlist", "therapist_digests"):
            overrides.enter_context(getattr(container, provider).override(None))
        case.scheduler = container.scheduler_service()
        assert case.scheduler._recurring.booking_service.notifications is case.scheduler.notifications
        assert isinstance(case.scheduler.notifications, NotificationService)
        await _problem(case)
        case.bot.send_message.assert_not_awaited()
        await case.scheduler.deliver_notifications(case.context)
        assert case.bot.send_message.await_count == 2
        from appointment_bot.booking_presentation import booking_timezone_label
        delivered = {call.kwargs["chat_id"]: call.kwargs["text"]
                     for call in case.bot.send_message.await_args_list}
        assert booking_timezone_label() in delivered[101]
        assert booking_timezone_label() not in delivered[1001]
        assert all(status == "sent" for _, status, _ in _rows(case).values())


@pytest.mark.asyncio
async def test_problem_retries_failed_therapist_without_repeating_client_after_restart(notices):
    case = notices
    attempts = []

    async def send(**kwargs):
        recipient = kwargs["chat_id"]
        attempts.append(recipient)
        if recipient == 1001 and attempts.count(1001) == 1:
            raise TimedOut("synthetic timeout")

    case.bot.send_message.side_effect = send
    await _problem(case)
    case.bot.send_message.assert_not_awaited()  # No Telegram wait under the recurring lock.
    assert _marker_count(case) == 1
    assert sorted(_rows(case).values()) == [(101, "pending", 0), (1001, "pending", 0)]

    await case.scheduler.deliver_notifications(case.context)
    assert sorted(_rows(case).values()) == [(101, "sent", 1), (1001, "pending", 1)]
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    assert attempts == [101, 1001]

    case.scheduler = case.restart()
    case.clock.now += 31
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    assert attempts == [101, 1001, 1001]
    assert sorted(_rows(case).values()) == [(101, "sent", 1), (1001, "sent", 2)]
    assert _marker_count(case) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("forbidden_recipient", [101, 1001])
async def test_forbidden_recipient_is_terminal_and_does_not_block_the_other(notices, forbidden_recipient):
    case = notices

    async def send(**kwargs):
        if kwargs["chat_id"] == forbidden_recipient:
            raise Forbidden("synthetic forbidden")

    case.bot.send_message.side_effect = send
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    case.clock.now += 100
    case.scheduler = case.restart()
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    assert case.bot.send_message.await_count == 2
    assert {recipient: status for recipient, status, _ in _rows(case).values()} == {
        101: "failed" if forbidden_recipient == 101 else "sent",
        1001: "failed" if forbidden_recipient == 1001 else "sent",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_enqueue", [1, 2])
async def test_outbox_intents_and_date_marker_roll_back_together(notices, monkeypatch, failed_enqueue):
    case = notices
    outbox = case.scheduler.notifications
    original = outbox.enqueue
    calls = 0

    def enqueue(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        if calls == failed_enqueue:
            raise RuntimeError("synthetic persistence failure")
        return result

    monkeypatch.setattr(outbox, "enqueue", enqueue)
    with pytest.raises(RuntimeError, match="synthetic persistence failure"):
        await _problem(case)
    assert _marker_count(case) == 0
    assert _rows(case) == {}
    case.bot.send_message.assert_not_awaited()
    monkeypatch.setattr(outbox, "enqueue", original)
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    assert _marker_count(case) == 1 and len(_rows(case)) == 2
    assert case.bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_changed_rule_gets_new_notice_keys_for_the_same_date(notices):
    case = notices
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    original_keys = set(_rows(case))
    with case.db.get_session() as session:
        RecurringBookingRepository(session).create_or_update(101, case.target.weekday(), "13:00")
        case.rule = RecurringBookingRepository(session).get_candidates()[0]
    assert _marker_count(case) == 0
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    assert len(set(_rows(case)) - original_keys) == 2
    assert case.bot.send_message.await_count == 4
    assert _marker_count(case) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("admin_id, count", [(None, 1), (101, 2)])
async def test_optional_or_same_client_therapist_has_distinct_delivery_intents(notices, monkeypatch, admin_id, count):
    case = notices
    monkeypatch.setattr(recurring.settings, "NOTIFY_USER_ID", admin_id)
    await _problem(case)
    await _problem(case)
    await case.scheduler.deliver_notifications(case.context)
    assert len(_rows(case)) == count
    assert case.bot.send_message.await_count == count


@pytest.mark.asyncio
async def test_legacy_transient_therapist_error_does_not_mark_date_delivered(notices):
    case = notices
    scanner = recurring.RecurringBookingScheduler(case.db, BookingService())
    case.scheduler._recurring = scanner
    scanner._send_notification = AsyncMock(side_effect=[None, TimedOut("synthetic"), None, None])
    await _problem(case)
    assert _marker_count(case) == 0
    await _problem(case)
    assert _marker_count(case) == 1
    await _problem(case)
    assert scanner._send_notification.await_count == 4


@pytest.mark.asyncio
async def test_legacy_forbidden_therapist_is_terminal(notices):
    case = notices
    scanner = recurring.RecurringBookingScheduler(case.db, BookingService())
    case.scheduler._recurring = scanner
    scanner._send_notification = AsyncMock(side_effect=[None, Forbidden("synthetic")])
    await _problem(case)
    await _problem(case)
    assert _marker_count(case) == 1
    assert scanner._send_notification.await_count == 2
