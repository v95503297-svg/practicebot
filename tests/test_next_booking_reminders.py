"""Follow-up reminders: synthetic SQLite, mocked Calendar and Telegram only."""

import asyncio
import copy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic import command
from sqlalchemy import event as sqlalchemy_event

from appointment_bot import next_booking_reminders as module
from appointment_bot.attendance import _occurrence
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import (
    BlockedUser, Client, ClientArchive, MeetingHistoryProfile, MeetingRecord, NotificationOutbox,
    PendingReschedule, PendingRecurringOperation, RecurringBooking, RecurringPause, SessionAttendance,
)
from appointment_bot.database_schema import LATEST_REVISION, validate_schema
from appointment_bot.migrations import _make_config, current_revision
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import ClientRepository
from scenario_support import _clone_scenario_database

NOW = int(dt.datetime(2026, 9, 26, 12, tzinfo=dt.timezone.utc).timestamp())
MID = "a" * 32


def event(*, event_id="source", end=NOW - 86400, owner=101):
    return dict(id=event_id, summary="Клиент записан (Synthetic)",
                start={"dateTime": dt.datetime.fromtimestamp(end - 3300, dt.timezone.utc).isoformat()},
                end={"dateTime": dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat()},
                extendedProperties={"private": {"telegram_chat_id": str(owner)}})


def record(value, meeting_id=MID):
    start, end, identity, _, owner = _occurrence(value)
    return MeetingRecord(meeting_id=meeting_id, chat_id=owner, calendar_key=settings.CALENDAR_ID,
        event_id=value["id"], start_iso=start, end_iso=end, identity=identity, recurring=0,
        state="scheduled", source="bot", actor="client", created_at=NOW - 200000, updated_at=NOW - 200000)


@pytest.fixture
def followup(tmp_path, migrated_scenario_template, monkeypatch):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "followup.sqlite3")
    value = event()
    with db.get_session() as session, session.begin():
        session.add(Client(chat_id=101, name="Synthetic", next_booking_since=NOW - 200000))
        session.add(MeetingHistoryProfile(chat_id=101, created_at=NOW - 200000, generation="b" * 32, legacy_import_allowed=0))
        session.add(record(value))
    clock = [NOW]
    notifications = NotificationService(db, clock=lambda: clock[0], lease_seconds=60)
    lock = asyncio.Lock()
    booking = SimpleNamespace(_get_user_operation_lock=lambda chat_id: lock)
    service = module.NextBookingReminderService(db, booking, notifications, clock=lambda: clock[0])
    calendar = AsyncMock(return_value=[value])
    monkeypatch.setattr(module.calendar, "list_events", calendar)
    bot = SimpleNamespace(send_message=AsyncMock())
    yield SimpleNamespace(db=db, now=clock, outbox=notifications, service=service, calendar=calendar,
                          bot=bot, source=value, lock=lock, key="next_booking:" + MID)
    db.engine.dispose()


def outbox_row(f):
    with f.db.get_session() as session:
        row = session.get(NotificationOutbox, f.key)
        return None if row is None else {col.name: getattr(row, col.name) for col in row.__table__.columns}


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_count", [1, 50])
async def test_candidate_scan_reads_one_snapshot_without_per_client_queries(followup, candidate_count):
    f = followup
    with f.db.get_session() as session, session.begin():
        session.get(Client, 101).next_booking_hours = 48
        for index in range(1, candidate_count):
            chat_id = 101 + index
            session.add(Client(chat_id=chat_id, name="Synthetic", next_booking_hours=48,
                               next_booking_since=NOW - 200000))
            session.add(MeetingHistoryProfile(chat_id=chat_id, created_at=NOW - 200000,
                                              generation=f"{index:032x}", legacy_import_allowed=0))
            session.add(record(event(event_id=f"source-{index}", owner=chat_id), f"{index:032x}"))
    reads = []

    def record_read(connection, cursor, statement, parameters, context, executemany):
        if cursor.description is not None:
            reads.append(len(cursor.description))

    sqlalchemy_event.listen(f.db.engine, "after_cursor_execute", record_read)
    try:
        # All candidates are eligible for scanning but their delay has not elapsed.
        assert await f.service.scan() == 0
    finally:
        sqlalchemy_event.remove(f.db.engine, "after_cursor_execute", record_read)
    assert len(reads) == 1
    f.calendar.assert_not_awaited()
    f.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_delivery_validation_reads_fresh_snapshots_on_both_sides_of_calendar(followup):
    f = followup
    reads = []

    def record_read(connection, cursor, statement, parameters, context, executemany):
        if cursor.description is not None:
            reads.append(len(cursor.description))

    sqlalchemy_event.listen(f.db.engine, "after_cursor_execute", record_read)
    try:
        assert await f.service.validate(dict(key=f.key, recipient_id=101, subject_id=101))
    finally:
        sqlalchemy_event.remove(f.db.engine, "after_cursor_execute", record_read)
    assert len(reads) == 2
    f.calendar.assert_awaited_once()


@pytest.mark.asyncio
async def test_default_one_day_message_buttons_restart_dedupe_and_no_calendar_in_scan(followup):
    f = followup
    assert await f.service.scan() == 1
    f.calendar.assert_not_awaited()
    assert await f.service.scan() == 0
    assert (await f.outbox.deliver(f.bot))["sent"] == 1
    kwargs = f.bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == 101 and "Мои настройки" in kwargs["text"]
    assert [row[0].callback_data for row in kwargs["reply_markup"].inline_keyboard] == [
        "next_booking:book", "next_booking:regular", "next_booking:settings"]
    params = f.calendar.call_args.args[0]
    assert "timeMax" not in params and params["privateExtendedProperty"] == "telegram_chat_id=101"
    restarted = module.NextBookingReminderService(f.db, f.service.booking_service, f.outbox, clock=lambda: f.now[0])
    assert await restarted.scan() == 0
    assert (await f.outbox.deliver(f.bot))["sent"] == 0
    assert f.bot.send_message.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [12, 24, 48, 72, 168])
async def test_delay_is_measured_from_end_not_start(followup, hours):
    f = followup
    with f.db.get_session() as session, session.begin():
        session.get(Client, 101).next_booking_hours = hours
    f.now[0] = NOW - 86400 + hours * 3600 - 1
    # All tested due times fall in the allowed Moscow window (03:00 for 12h
    # is tested by choosing UTC-09:00 explicitly).
    if hours == 12:
        with f.db.get_session() as session, session.begin():
            session.get(Client, 101).timezone_name = "UTC-09:00"
    assert await f.service.scan() == 0
    f.now[0] += 1
    assert await f.service.scan() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["off", "blocked", "recurring", "reschedule", "recurring_pending", "pause", "no_show", "cancelled", "uncertain", "future", "newer_no_show", "old", "expired"])
async def test_local_exclusions_do_not_queue(followup, reason):
    f = followup
    with f.db.get_session() as session, session.begin():
        client, source = session.get(Client, 101), session.get(MeetingRecord, MID)
        if reason == "off": client.next_booking_hours = None
        elif reason == "blocked": session.add(BlockedUser(chat_id=101, blocked_by=1001))
        elif reason == "recurring": session.add(RecurringBooking(chat_id=101, day_of_week=1, time="12:00"))
        elif reason == "reschedule": session.add(PendingReschedule(chat_id=101, payload="{}"))
        elif reason == "recurring_pending": session.add(PendingRecurringOperation(chat_id=101, kind="cancellation", payload="{}"))
        elif reason == "pause": session.add(RecurringPause(chat_id=101, rule_id=1, rule_day=1, rule_time="12:00", from_on="2026-09-25", resume_on="2026-10-25", operation="pause", phase="paused", payload="{}"))
        elif reason in ("cancelled", "uncertain"): source.state = reason
        elif reason in ("future", "newer_no_show"):
            session.add(record(event(event_id="other", end=NOW + (86400 if reason == "future" else -100)), "c" * 32))
        elif reason == "old": client.next_booking_since = NOW
        elif reason == "expired": f.now[0] += module.EXPIRY + 1
        elif reason == "no_show": session.add(SessionAttendance(calendar_key=source.calendar_key, event_id=source.event_id,
            start_iso=source.start_iso, end_iso=source.end_iso, identity=source.identity, chat_id=101,
            no_show=1, version="a" * 32, marked_by=1001, marked_at=NOW))
    assert await f.service.scan() == 0
    f.calendar.assert_not_awaited()
    f.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "cancelled", "foreign", "moved", "renamed", "alter", "future", "latest", "malformed"])
async def test_fresh_calendar_proof_required_and_any_future_booking_prevents_delivery(followup, change):
    f = followup
    assert await f.service.scan() == 1
    source = copy.deepcopy(f.source)
    events = [source]
    if change == "missing": events = []
    elif change == "cancelled": source["status"] = "cancelled"
    elif change == "foreign": source["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif change == "moved": source["start"]["dateTime"] = "2026-09-25T10:30:00+00:00"
    elif change == "renamed": source["summary"] = "Клиент записан (other)"
    elif change == "alter": source["summary"] = "Alter: Synthetic"
    elif change == "future": events += [event(event_id="future", end=NOW + 180 * 86400)]
    elif change == "latest": events += [event(event_id="later-ended", end=NOW - 3600)]
    elif change == "malformed": events += [{"id": "malformed"}]
    f.calendar.return_value = events
    assert (await f.outbox.deliver(f.bot))["suppressed"] == 1
    f.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_calendar_error_retries_without_treating_it_as_empty(followup):
    f = followup
    await f.service.scan()
    f.calendar.side_effect = RuntimeError("PRIVATE_CALENDAR_CONTENT")
    assert (await f.outbox.deliver(f.bot))["retry"] == 1
    f.bot.send_message.assert_not_awaited()
    assert outbox_row(f)["status"] == "pending"
    f.calendar.side_effect = None
    f.now[0] += 60
    assert (await f.outbox.deliver(f.bot))["sent"] == 1


@pytest.mark.asyncio
async def test_pending_delivery_quiet_hours_and_busy_lock_do_not_consume_attempts(followup):
    f = followup
    await f.service.scan()
    async with f.lock:
        assert (await f.outbox.deliver(f.bot))["retry"] == 1
    assert outbox_row(f)["attempts"] == 0
    f.now[0] = int(dt.datetime(2026, 9, 26, 20, tzinfo=dt.timezone.utc).timestamp())
    assert (await f.outbox.deliver(f.bot))["retry"] == 1
    assert outbox_row(f)["attempts"] == 0
    f.calendar.assert_not_awaited()
    f.now[0] = int(dt.datetime(2026, 9, 27, 6, tzinfo=dt.timezone.utc).timestamp())

    async def send(**kwargs):
        assert f.lock.locked()
    f.bot.send_message.side_effect = send
    assert (await f.outbox.deliver(f.bot))["sent"] == 1
    assert not f.lock.locked()


@pytest.mark.parametrize("utc,zone,quiet", [
    ("2026-10-24T07:00:00+00:00", "Europe/Berlin", False),
    ("2026-10-25T07:00:00+00:00", "Europe/Berlin", True),
    ("2026-10-25T08:00:00+00:00", "Europe/Berlin", False),
    ("2026-03-28T07:00:00+00:00", "Europe/Berlin", True),
    ("2026-03-29T07:00:00+00:00", "Europe/Berlin", False),
    ("2026-09-26T02:00:00+00:00", "Asia/Ho_Chi_Minh", False),
    ("2026-09-26T15:00:00+00:00", "Asia/Ho_Chi_Minh", True),
])
def test_quiet_hours_follow_actual_dst(utc, zone, quiet):
    assert bool(module.quiet_delay(dt.datetime.fromisoformat(utc).timestamp(), zone)) is quiet


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "off", "blocked", "no_show", "new_epoch", "deleted_profile", "deleted_client", "delay", "future", "moved",
])
async def test_changes_during_calendar_read_are_rechecked(followup, change):
    f = followup
    await f.service.scan()
    async def read(*args, **kwargs):
        assert f.lock.locked()
        with f.db.get_session() as session, session.begin():
            if change == "off": session.get(Client, 101).next_booking_hours = None
            elif change == "delay": session.get(Client, 101).next_booking_hours = 72
            elif change == "blocked": session.add(BlockedUser(chat_id=101, blocked_by=1001))
            elif change == "new_epoch": session.get(MeetingHistoryProfile, 101).generation = "d" * 32
            elif change == "deleted_profile": session.delete(session.get(MeetingHistoryProfile, 101))
            elif change == "deleted_client": session.delete(session.get(Client, 101))
            elif change == "future": session.add(record(event(event_id="new-booking", end=NOW + 86400), "c" * 32))
            elif change == "moved": session.get(MeetingRecord, MID).event_id = "destination"
            else:
                row = session.get(MeetingRecord, MID)
                session.add(SessionAttendance(calendar_key=row.calendar_key, event_id=row.event_id, start_iso=row.start_iso,
                    end_iso=row.end_iso, identity=row.identity, chat_id=101, no_show=1, version="a" * 32, marked_by=1001, marked_at=NOW))
        return [f.source]
    f.calendar.side_effect = read
    assert (await f.outbox.deliver(f.bot))["retry" if change == "delay" else "suppressed"] == 1
    f.bot.send_message.assert_not_awaited()
    assert not f.lock.locked()


@pytest.mark.asyncio
async def test_quiet_nudge_never_holds_up_booking_or_cancellation(followup):
    f = followup
    await f.service.scan()
    f.now[0] += 8 * 3600  # 23:00 Moscow: only the optional nudge is postponed.
    booking = f.outbox.enqueue("booking:urgent", 101, "Your booking is confirmed", subject_id=101)
    cancellation = f.outbox.enqueue("cancellation:urgent", 101, "Your booking was cancelled", subject_id=101)
    result = await f.outbox.deliver(f.bot)
    assert result["sent"] == 2 and result["retry"] == 1
    assert [call.kwargs["text"] for call in f.bot.send_message.call_args_list] == [
        "Your booking is confirmed", "Your booking was cancelled"]
    with f.db.get_session() as session:
        assert session.get(NotificationOutbox, booking).status == "sent"
        assert session.get(NotificationOutbox, cancellation).status == "sent"
    assert outbox_row(f)["status"] == "pending"


@pytest.mark.asyncio
async def test_duplicate_calendar_meetings_at_same_time_only_queue_one_followup(followup):
    f = followup
    duplicate = event(event_id="duplicate")
    with f.db.get_session() as session, session.begin():
        session.add(record(duplicate, "c" * 32))
    f.calendar.return_value = [f.source, duplicate]
    assert await f.service.scan() == 1
    assert (await f.outbox.deliver(f.bot))["sent"] == 1
    f.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_corrupt_ended_record_does_not_poison_other_clients_batch(followup):
    f = followup
    with f.db.get_session() as session, session.begin():
        session.add(Client(chat_id=202, name="Synthetic", next_booking_since=NOW - 200000))
        session.add(MeetingHistoryProfile(chat_id=202, generation="c" * 32, created_at=1, legacy_import_allowed=0))
        broken = record(event(owner=202), "d" * 32)
        broken.end_iso = "2026-09-25T12:broken"
        session.add(broken)
    assert await f.service.scan() == 1


@pytest.mark.asyncio
async def test_sender_missing_required_guard_fails_closed(followup):
    f = followup
    await f.service.scan()
    sender = NotificationService(f.db, clock=lambda: f.now[0])
    assert (await sender.deliver(f.bot))["retry"] == 1
    f.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_logical_meeting_does_not_rearm_after_transfer(followup):
    f = followup
    await f.service.scan()
    assert (await f.outbox.deliver(f.bot))["sent"] == 1
    moved = event(event_id="destination", end=NOW)
    with f.db.get_session() as session, session.begin():
        row = session.get(MeetingRecord, MID)
        fresh = record(moved)
        row.event_id, row.start_iso, row.end_iso, row.identity = fresh.event_id, fresh.start_iso, fresh.end_iso, fresh.identity
    f.now[0] += 86400
    assert await f.service.scan() == 0
    f.bot.send_message.assert_awaited_once()


def test_schema_and_model_index_match_and_scan_is_indexed(followup):
    from sqlalchemy import inspect
    f = followup
    expected = next(index for index in MeetingRecord.__table__.indexes if index.name == "ix_meeting_records_ended")
    index = next(index for index in inspect(f.db.engine).get_indexes("meeting_records") if index["name"] == expected.name)
    assert index["column_names"] == [column.name for column in expected.columns] == ["state", "end_iso"]
    with f.db.get_session() as session:
        query = f.service._query(session, NOW)
        sql = str(query.statement.compile(dialect=f.db.engine.dialect, compile_kwargs={"literal_binds": True}))
        rows = session.connection().exec_driver_sql("EXPLAIN QUERY PLAN " + sql).all()
        assert any("ix_meeting_records_ended" in row[3] for row in rows)


@pytest.mark.asyncio
async def test_scheduler_throttles_scan_without_adding_an_unmonitored_worker(followup):
    from appointment_bot.scheduler import SchedulerService
    f = followup
    worker = SimpleNamespace(scan=AsyncMock(return_value=1))
    scheduler = SchedulerService(f.db, f.service.booking_service, next_booking_reminders=worker)
    assert await scheduler.scan_next_booking_reminders(None) == 1
    assert await scheduler.scan_next_booking_reminders(None) is None
    scheduler._last_next_booking_scan -= 301
    assert await scheduler.scan_next_booking_reminders(None) == 1
    assert worker.scan.await_count == 2 and scheduler._active_client_operations == 0


@pytest.mark.parametrize("point", [
    ("after", "ALTER TABLE clients ADD COLUMN next_booking_hours"),
    ("after", "ALTER TABLE clients ADD COLUMN next_booking_since"),
    ("after", "UPDATE clients SET next_booking_since"),
    ("after", "CREATE INDEX ix_meeting_records_ended"),
    ("after", "UPDATE alembic_version"),
])
def test_interrupted_migration_is_atomic_and_retryable(tmp_path, point):
    from appointment_bot.migrations import upgrade_database
    from test_therapist_absence_migration_atomicity import _fail_at, _snapshot
    db = Database(f"sqlite:///{(tmp_path / 'atomic-followup.db').as_posix()}")
    try:
        upgrade_database(db.engine, "0022_client_timezones")
        with db.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO clients(chat_id,name,reminder_hours) VALUES(101,'Synthetic',NULL)")
        original = _snapshot(db.engine)
        # Inject in this migration, not an unrelated future head revision.
        with _fail_at(db.engine, point, "0023_next_booking_reminders"):
            db.migrate()
        assert current_revision(db.engine) == "0022_client_timezones" and _snapshot(db.engine) == original
        db.migrate()
        assert current_revision(db.engine) == LATEST_REVISION
        with db.get_session() as session:
            client = session.get(Client, 101)
            assert client.next_booking_hours == 24 and client.reminder_hours is None
    finally:
        db.engine.dispose()


@pytest.mark.asyncio
async def test_archive_only_filters_list_and_does_not_disable_nudge(followup):
    f = followup
    with f.db.get_session() as session, session.begin():
        session.add(ClientArchive(chat_id=101, archived=1, version="a" * 32, updated_by=1001, updated_at=NOW))
    assert await f.service.scan() == 1
    assert (await f.outbox.deliver(f.bot))["sent"] == 1


@pytest.mark.asyncio
async def test_opt_out_restart_reenable_no_backlog_and_delete_cleans_state(followup):
    f = followup
    assert await f.service.scan() == 1
    assert module.set_preference(f.db, 101, None, expected_profile="b" * 32, expected_hours=24, now=NOW)
    assert outbox_row(f)["status"] == "suppressed" and not outbox_row(f)["text"]
    f.db.migrate()
    assert module.read_preference(f.db, 101) == (None, "b" * 32)
    assert not module.set_preference(f.db, 101, 48, expected_profile="b" * 32, expected_hours=24, now=NOW)
    assert not module.set_preference(f.db, 101, 48, expected_profile="c" * 32, expected_hours=None, now=NOW)
    assert module.set_preference(f.db, 101, 48, expected_profile="b" * 32, expected_hours=None, now=NOW)
    assert await f.service.scan() == 0
    with f.db.get_session() as session:
        assert ClientRepository(session).delete_all_user_data(101)
        assert session.query(NotificationOutbox).count() == session.query(MeetingRecord).count() == 0
        assert ClientRepository(session).save(Client(chat_id=101, name="New lifetime"))
        assert session.get(Client, 101).next_booking_hours == 24
    assert not module.set_preference(f.db, 101, None, expected_profile="b" * 32, expected_hours=24)


def test_migration_enables_existing_profiles_once_preserving_both_session_reminders(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'migration.db').as_posix()}")
    try:
        with db.engine.connect() as connection:
            config = _make_config(connection)
            command.upgrade(config, "0022_client_timezones")
            connection.exec_driver_sql("INSERT INTO clients(chat_id,name,reminder_hours,second_reminder_hours) VALUES (101,'Synthetic',NULL,2)")
            connection.commit()
        before = int(module.time.time())
        db.migrate()
        with db.get_session() as session:
            client = session.get(Client, 101)
            assert client.next_booking_hours == 24 and client.next_booking_since >= before
            assert client.reminder_hours is None and client.second_reminder_hours == 2
            client.next_booking_hours = None
            session.commit()
        db.migrate()
        with db.get_session() as session:
            assert session.get(Client, 101).next_booking_hours is None
            session.add(Client(chat_id=202, name="New synthetic"))
            session.commit()
            assert session.get(Client, 202).next_booking_hours == 24
            assert session.get(Client, 202).next_booking_since >= before
        assert current_revision(db.engine) == LATEST_REVISION
        with db.engine.connect() as connection:
            validate_schema(connection.connection.driver_connection)
            with pytest.raises(RuntimeError, match="Cannot downgrade"):
                command.downgrade(_make_config(connection), "0022_client_timezones")
    finally:
        db.engine.dispose()
