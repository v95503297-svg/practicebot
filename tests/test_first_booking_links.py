"""First-booking shortcuts persist across retries/restarts, using fake Calendar."""

import asyncio
import json
import re
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import seed_completed_meeting
import pytest_asyncio
from telegram.error import NetworkError, RetryAfter

from appointment_bot import google_calendar_services as calendar
from appointment_bot.config import settings
from appointment_bot.database_models import BlockedUser, Client, ClientBookingState, ClientSessionLink, NotificationOutbox
from appointment_bot.first_booking import booking_operation, enqueue_confirmed_booking
from appointment_bot.notifications import NotificationService
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from appointment_bot.therapist_profile import FIRST_SESSION_PREPARATION_TEXT


@pytest_asyncio.fixture
async def first_case(booking_scenario):
    s = booking_scenario
    now = [10000000000]
    notifications = NotificationService(s.db, clock=lambda: now[0])
    return SimpleNamespace(s=s, notifications=notifications, booking=BookingService(notifications), now=now)


def state(db, chat_id=101):
    with db.get_session() as session:
        row = session.get(ClientBookingState, chat_id)
        return ({name: getattr(row, name) for name in ("chat_id", "first_operation", "setup_token", "created_at")}
                if row is not None else None)


def notice(db, key):
    with db.get_session() as session:
        row = session.get(NotificationOutbox, key)
        return {column.name: getattr(row, column.name) for column in NotificationOutbox.__table__.columns}


def preparation_notices(db, chat_id=101):
    with db.get_session() as session:
        return [{column.name: getattr(row, column.name) for column in NotificationOutbox.__table__.columns}
                for row in session.query(NotificationOutbox).filter_by(kind="first_session", recipient_id=chat_id)]


def add_slot(case, event_id="first", days=2):
    return case.s.calendar.slot(case.s.calendar.add_slot(event_id, days=days))


async def book(case, slot, chat_id=101, **kwargs):
    assert await case.booking.book_appointment(chat_id, "Synthetic Client", "@synthetic", slot, **kwargs)
    return notice(case.s.db, case.booking.booking_notification_key(slot))


@pytest.mark.asyncio
async def test_only_first_admin_notification_has_opaque_setup_button(first_case):
    c = first_case
    first = add_slot(c)
    first_notice = await book(c, first)
    first_state = state(c.s.db)
    markup = json.loads(first_notice["markup_json"])
    button = markup["inline_keyboard"][0][0]
    assert button["text"] == "Добавить ссылку"
    assert re.fullmatch(r"admin_link:first:[0-9a-f]{32}", button["callback_data"])
    assert first_state["first_operation"] == booking_operation(c.booking.booking_notification_key(first))
    assert button["callback_data"].endswith(first_state["setup_token"])
    assert first_notice["recipient_id"] == settings.NOTIFY_USER_ID
    client_notice = notice(c.s.db, c.booking.booking_client_notification_key(first))
    assert "admin_link:" not in client_notice["markup_json"]
    assert await c.booking.cancel_appointment("first", 101)
    assert (await book(c, add_slot(c, "second", 3)))["markup_json"] is None
    assert state(c.s.db) == first_state
    # Each client has their own independent first marker.
    assert (await book(c, add_slot(c, "other-client", 4), 202))["markup_json"] is not None
    for chat_id in (101, 202):
        notes = preparation_notices(c.s.db, chat_id)
        assert len(notes) == 1
        assert notes[0]["subject_id"] == chat_id
        assert notes[0]["text"] == FIRST_SESSION_PREPARATION_TEXT
        assert notes[0]["markup_json"] is None  # Never replace the client's current menu.


@pytest.mark.asyncio
async def test_cancellation_and_restart_do_not_reset_first_booking(first_case):
    c = first_case
    original = add_slot(c)
    await book(c, original)
    initial = state(c.s.db)
    assert await c.booking.cancel_appointment("first", 101)
    c.booking = BookingService(NotificationService(c.s.db))
    refreshed = c.s.calendar.slot("first")
    assert refreshed["etag"] != original["etag"]
    assert (await book(c, refreshed))["markup_json"] is None
    assert state(c.s.db) == initial
    assert len(preparation_notices(c.s.db)) == 1


@pytest.mark.asyncio
async def test_outbox_retry_and_notify_fallback_reuse_original_single_button(first_case):
    c = first_case
    selected = add_slot(c)
    original = await book(c, selected)
    key = original["key"]
    c.s.bot.send_message = AsyncMock(side_effect=NetworkError("synthetic transport failure"))
    assert (await c.notifications.deliver(c.s.bot, key=key))["retry"] == 1
    c.now[0] += 60
    c.booking = BookingService(NotificationService(c.s.db, clock=lambda: c.now[0]))
    c.s.bot.send_message = AsyncMock()
    await c.booking.notify_admin_of_new_booking(c.s.bot, 101, "Changed synthetic", None, selected)
    assert notice(c.s.db, key)["markup_json"] == original["markup_json"]
    c.s.bot.send_message.assert_awaited_once()
    assert c.s.bot.send_message.await_args.kwargs["reply_markup"].to_dict() == json.loads(original["markup_json"])
    await c.booking.notify_admin_of_new_booking(c.s.bot, 101, "Changed synthetic", None, selected)
    c.s.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_notification_only_fallback_cannot_claim_first_booking(first_case):
    c = first_case
    selected = add_slot(c)
    await c.booking.notify_admin_of_new_booking(c.s.bot, 101, "Synthetic", None, selected)
    assert state(c.s.db) is None
    assert notice(c.s.db, c.booking.booking_notification_key(selected))["markup_json"] is None
    assert c.s.calendar.writes == []
    assert preparation_notices(c.s.db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [calendar.CalendarConflictError, calendar.CalendarWriteUncertainError])
async def test_failed_or_unconfirmed_calendar_write_never_claims_first(first_case, monkeypatch, error):
    c = first_case
    monkeypatch.setattr(calendar, "update_event", AsyncMock(side_effect=error("Synthetic failure")))
    with pytest.raises(error):
        await c.booking.book_appointment(101, "Synthetic", None, add_slot(c))
    assert state(c.s.db) is None
    with c.s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0


@pytest.mark.asyncio
async def test_enqueue_failure_rolls_back_marker_and_later_booking_is_not_false_first(first_case, monkeypatch, caplog):
    c = first_case
    enqueue = c.notifications.enqueue
    def fail(*args, **kwargs):
        raise RuntimeError("https://private.invalid/room?token=synthetic-secret")
    monkeypatch.setattr(c.notifications, "enqueue", fail)
    selected = add_slot(c)
    assert await c.booking.book_appointment(101, "Synthetic", None, selected)
    assert state(c.s.db) is None
    with c.s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0
    assert "private.invalid" not in caplog.text and "synthetic-secret" not in caplog.text
    monkeypatch.setattr(c.notifications, "enqueue", enqueue)
    assert await c.booking.cancel_appointment("first", 101)
    later = await book(c, add_slot(c, "later", 3))
    assert later["markup_json"] is None
    assert state(c.s.db)["first_operation"] is None
    assert preparation_notices(c.s.db) == []


@pytest.mark.asyncio
async def test_concurrent_instances_create_one_first_shortcut(first_case):
    seed_completed_meeting(first_case.s)
    c = first_case
    other = BookingService(NotificationService(c.s.db))
    selected = [add_slot(c), add_slot(c, "second", 3)]
    results = await asyncio.gather(
        c.booking.book_appointment(101, "Synthetic", None, selected[0]),
        other.book_appointment(101, "Synthetic", None, selected[1]),
    )
    assert results == [True, True]
    rows = [notice(c.s.db, c.booking.booking_notification_key(item)) for item in selected]
    assert sum(row["markup_json"] is not None for row in rows) == 1
    with c.s.db.get_session() as session:
        assert session.query(ClientBookingState).count() == 1
    assert len(preparation_notices(c.s.db)) == 1


@pytest.mark.asyncio
async def test_legacy_unknown_marker_never_becomes_first(first_case):
    c = first_case
    with c.s.db.get_session() as session:
        session.add(ClientBookingState(chat_id=101, first_operation=None, setup_token=None, created_at=1))
        session.commit()
    assert (await book(c, add_slot(c)))["markup_json"] is None
    assert state(c.s.db)["first_operation"] is None
    assert preparation_notices(c.s.db) == []


@pytest.mark.asyncio
async def test_recurring_first_booking_keeps_shortcut_and_durable_client_notices(first_case):
    c = first_case
    selected = add_slot(c)
    assert (await book(c, selected, recurring_subscription_id=17))["markup_json"] is not None
    assert (await book(c, add_slot(c, "next-week", 9), recurring_subscription_id=17))["markup_json"] is None
    with c.s.db.get_session() as session:
        notices = session.query(NotificationOutbox).filter_by(recipient_id=101, kind="booking").all()
        assert len(notices) == 2
        assert all(row.status == "pending" and "Создана регулярная запись" in row.text for row in notices)
        assert len({row.key for row in notices}) == 2
    assert len(preparation_notices(c.s.db)) == 1


@pytest.mark.asyncio
async def test_admin_booking_first_belongs_to_subject_not_actor(first_case):
    c = first_case
    add_slot(c)
    scheduler = SchedulerService(c.s.db, c.booking, notifications=c.notifications)
    admin = settings.ADMIN_IDS[0]
    options = await scheduler.admin_booking_options(admin, 101)
    selected = next(iter(options["slots_by_date"].values()))[0]
    result = await scheduler.admin_book_appointment(admin, 101, options["client"], selected)
    assert notice(c.s.db, result["admin_notification_key"])["markup_json"] is not None
    assert state(c.s.db, 101) is not None
    assert state(c.s.db, admin) is None
    assert len(preparation_notices(c.s.db, 101)) == 1
    assert preparation_notices(c.s.db, admin) == []


@pytest.mark.asyncio
async def test_rescheduling_never_creates_or_resets_first_marker(first_case):
    c = first_case
    original = add_slot(c)
    await book(c, original)
    before = state(c.s.db)
    target = add_slot(c, "destination", 3)
    source = deepcopy(c.s.calendar.events["first"])
    assert (await c.s.reschedule.start(101, source, target)).status == "success"
    assert state(c.s.db) == before
    with c.s.db.get_session() as session:
        rows = session.query(NotificationOutbox).all()
        assert sum(bool(row.markup_json and "admin_link:first:" in row.markup_json) for row in rows) == 1
    assert len(preparation_notices(c.s.db)) == 1


@pytest.mark.asyncio
async def test_missing_client_is_not_recreated_by_confirmed_callback(first_case):
    c = first_case
    with c.s.db.get_session() as session:
        session.delete(session.get(Client, 101))
        session.commit()
    assert enqueue_confirmed_booking(c.s.db, c.notifications, 101, "booking:admin:synthetic", "Synthetic",
                                    settings.NOTIFY_USER_ID, history_identity="fake:v1") is None
    assert state(c.s.db) is None
    assert preparation_notices(c.s.db) == []


@pytest.mark.asyncio
async def test_marker_is_preserved_when_notifications_are_disabled(first_case):
    c = first_case
    c.booking = BookingService(db=c.s.db)
    assert await c.booking.book_appointment(101, "Synthetic", None, add_slot(c))
    assert state(c.s.db) is not None
    c.booking = BookingService(c.notifications)
    assert await c.booking.cancel_appointment("first", 101)
    assert (await book(c, add_slot(c, "later", 3)))["markup_json"] is None
    assert preparation_notices(c.s.db) == []


@pytest.mark.asyncio
async def test_first_shortcut_is_present_even_if_link_was_assigned_in_advance(first_case):
    c = first_case
    with c.s.db.get_session() as session:
        session.add(ClientSessionLink(chat_id=101, url="https://example.invalid/synthetic-room",
                                      session_key="a" * 24, version="b" * 32, updated_at=1,
                                      updated_by=settings.ADMIN_IDS[0]))
        session.commit()
    row = await book(c, add_slot(c))
    assert "admin_link:first:" in row["markup_json"]
    assert "synthetic-room" not in row["markup_json"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [NetworkError("synthetic transport failure"), RetryAfter(30)])
async def test_preparation_is_not_retried_after_failed_attempt_and_confirmation_still_delivers(first_case, error):
    c = first_case
    selected = add_slot(c)
    await book(c, selected)
    key = preparation_notices(c.s.db)[0]["key"]
    c.s.bot.send_message = AsyncMock(side_effect=error)
    assert (await c.notifications.deliver(c.s.bot, key=key))["failed"] == 1
    c.s.bot.send_message.assert_awaited_once_with(chat_id=101, text=FIRST_SESSION_PREPARATION_TEXT)
    restarted = NotificationService(c.s.db, clock=lambda: c.now[0])
    c.s.bot.send_message = AsyncMock()
    # Failure of an informational message must not block a real booking result.
    result_key = c.booking.booking_client_notification_key(selected)
    assert (await restarted.deliver(c.s.bot, key=result_key))["sent"] == 1
    c.now[0] += 60
    assert (await restarted.deliver(c.s.bot, key=key))["sent"] == 0
    c.s.bot.send_message.assert_awaited_once()  # Only the booking result, never the note again.
    assert notice(c.s.db, key)["status"] == "failed"
    assert len(c.s.calendar.writes) == 1


@pytest.mark.asyncio
async def test_existing_first_marker_never_backfills_preparation_after_outbox_cleanup(first_case):
    c = first_case
    selected = add_slot(c)
    await book(c, selected)
    before = state(c.s.db)
    with c.s.db.get_session() as session:
        session.query(NotificationOutbox).filter_by(kind="first_session").delete()
        session.commit()
    enqueue_confirmed_booking(c.s.db, c.notifications, 101, c.booking.booking_notification_key(selected),
                              "Synthetic", settings.NOTIFY_USER_ID,
                              history_identity=f"{selected['event_id']}:{selected['etag']}")
    assert state(c.s.db) == before
    assert preparation_notices(c.s.db) == []


@pytest.mark.asyncio
async def test_preparation_enqueue_failure_rolls_back_both_notices_and_first_marker(first_case, monkeypatch):
    c = first_case
    enqueue = c.notifications.enqueue
    def fail_preparation(key, *args, **kwargs):
        result = enqueue(key, *args, **kwargs)
        if key.startswith("first_session:"):
            raise RuntimeError("Synthetic preparation enqueue failure")
        return result
    monkeypatch.setattr(c.notifications, "enqueue", fail_preparation)
    with pytest.raises(RuntimeError):
        enqueue_confirmed_booking(c.s.db, c.notifications, 101, "booking:atomic", "Synthetic",
                                  settings.NOTIFY_USER_ID, history_identity="fake:v1")
    assert state(c.s.db) is None
    with c.s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0


@pytest.mark.asyncio
async def test_preparation_participates_in_callers_transaction(first_case):
    c = first_case
    with pytest.raises(RuntimeError):
        with c.s.db.get_session() as session:
            enqueue_confirmed_booking(c.s.db, c.notifications, 101, "booking:outer", "Synthetic",
                                      settings.NOTIFY_USER_ID, history_identity="fake:v1", session=session)
            assert session.query(NotificationOutbox).filter_by(kind="first_session").count() == 1
            raise RuntimeError("Synthetic caller rollback")
    assert state(c.s.db) is None
    assert preparation_notices(c.s.db) == []


@pytest.mark.asyncio
async def test_preparation_does_not_require_therapist_notification_recipient(first_case, monkeypatch):
    c = first_case
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", None)
    assert await c.booking.book_appointment(101, "Synthetic", None, add_slot(c))
    assert len(preparation_notices(c.s.db)) == 1
    with c.s.db.get_session() as session:
        assert all(row.recipient_id == 101 for row in session.query(NotificationOutbox))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["blocked", "deleted"])
async def test_preparation_not_delivered_to_blocked_or_deleted_client(first_case, change):
    c = first_case
    await book(c, add_slot(c))
    key = preparation_notices(c.s.db)[0]["key"]
    with c.s.db.get_session() as session:
        if change == "blocked":
            session.add(BlockedUser(chat_id=101, blocked_by=settings.ADMIN_IDS[0]))
        else:
            session.delete(session.get(Client, 101))
        session.commit()
    assert (await c.notifications.deliver(c.s.bot, key=key))["suppressed"] == 1
    c.s.bot.send_message.assert_not_awaited()
    assert notice(c.s.db, key)["text"] == ""


def test_preparation_is_compact_plain_text_and_uses_current_menu_names():
    assert len(FIRST_SESSION_PREPARATION_TEXT) < 1400
    assert len(FIRST_SESSION_PREPARATION_TEXT.encode("utf-16-le")) // 2 < 4096
    assert "50–55" not in FIRST_SESSION_PREPARATION_TEXT
    assert "очной встрече" not in FIRST_SESSION_PREPARATION_TEXT
    assert "«Мой профиль» → «Мои настройки» → «Видеосессия»" in FIRST_SESSION_PREPARATION_TEXT
    assert "http" not in FIRST_SESSION_PREPARATION_TEXT  # No private room link or external signup.


@pytest.mark.asyncio
@pytest.mark.parametrize("sent_before_crash", [False, True])
async def test_preparation_never_replays_an_expired_lease_after_crash(first_case, monkeypatch, sent_before_crash):
    c = first_case
    await book(c, add_slot(c))
    key = preparation_notices(c.s.db)[0]["key"]
    if sent_before_crash:
        def failed_ack(*args, **kwargs):
            raise RuntimeError("Synthetic DB outage after Telegram accepted message")
        monkeypatch.setattr(c.notifications, "_finish", failed_ack)
        with pytest.raises(RuntimeError):
            await c.notifications.deliver(c.s.bot, key=key)
        c.s.bot.send_message.assert_awaited_once()
    else:
        assert c.notifications._claim(key)["attempts"] == 1
        c.s.bot.send_message.assert_not_awaited()
    sent = c.s.bot.send_message.await_count
    c.now[0] += 121
    restarted = NotificationService(c.s.db, clock=lambda: c.now[0])
    for _ in range(2):
        assert (await restarted.deliver(c.s.bot, key=key))["sent"] == 0
    assert c.s.bot.send_message.await_count == sent
    assert notice(c.s.db, key)["status"] == "failed"


@pytest.mark.asyncio
async def test_preparation_survives_restart_before_first_attempt_and_cleanup_never_recreates_it(first_case):
    c = first_case
    selected = add_slot(c)
    await book(c, selected)
    key = preparation_notices(c.s.db)[0]["key"]
    restarted = NotificationService(c.s.db, clock=lambda: c.now[0])
    assert (await restarted.deliver(c.s.bot, key=key))["sent"] == 1
    c.now[0] += 31 * 86400
    assert restarted.cleanup() == 1
    assert notice(c.s.db, key)["text"] == ""
    enqueue_confirmed_booking(c.s.db, restarted, 101, c.booking.booking_notification_key(selected),
                              "Synthetic", settings.NOTIFY_USER_ID,
                              history_identity=f"{selected['event_id']}:{selected['etag']}")
    assert (await restarted.deliver(c.s.bot, key=key))["sent"] == 0
    c.s.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_first_booking_only_reads_client_identity_not_profile_text(first_case):
    from sqlalchemy import event
    c = first_case
    reads = []
    def capture(connection, cursor, statement, parameters, context, executemany):
        if cursor.description and "FROM clients" in statement:
            reads.append([column[0] for column in cursor.description])
    event.listen(c.s.db.engine, "after_cursor_execute", capture)
    try:
        enqueue_confirmed_booking(c.s.db, c.notifications, 101, "booking:projected", "Synthetic",
                                  settings.NOTIFY_USER_ID, history_identity="fake:v1")
    finally:
        event.remove(c.s.db.engine, "after_cursor_execute", capture)
    assert reads
    assert not {"name", "telegram_contact", "reminder_hours"}.intersection(
        column for columns in reads for column in columns)
