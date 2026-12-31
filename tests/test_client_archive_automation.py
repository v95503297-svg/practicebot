"""Automatic archive uses only confirmed activity and fake Calendar/temporary SQLite."""

import asyncio
import ast
import datetime as dt
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from appointment_bot import client_archive_automation as auto, meeting_history
from appointment_bot.client_archive import ArchiveRejected, ClientArchiveService
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import (
    AppointmentActivity, BlockedUser, Client, ClientArchive, MeetingHistoryProfile,
    PendingRecurringOperation, PendingReschedule, RecurringBooking, MeetingHistoryChange, MeetingRecord,
    RecurringPause,
)
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from scenario_support import _clone_scenario_database


NOW = DEFAULT_TIMEZONE.localize(dt.datetime(2030, 5, 31, 12))
OLD = int((NOW - dt.timedelta(days=150)).timestamp())


@pytest.fixture
def case(tmp_path, monkeypatch, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "auto-archive.sqlite3")
    with db.get_session() as session, session.begin():
        session.add_all([Client(chat_id=101, name="Synthetic"), Client(chat_id=1001, name="Admin")])
        session.add(MeetingHistoryProfile(chat_id=101, created_at=OLD, generation="a" * 32,
                                          legacy_import_allowed=0, revision=0))
    monkeypatch.setattr(settings, "ADMIN_IDS", [1001])
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", 1001)
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(auto.calendar, "list_events", read)
    forbidden = AsyncMock(side_effect=AssertionError("Calendar writes forbidden"))
    for name in ("create_event", "update_event", "delete_event"):
        monkeypatch.setattr(auto.calendar, name, forbidden)
    yield NS(db=db, service=auto.ClientArchiveAutomation(db), read=read)
    forbidden.assert_not_awaited()
    db.engine.dispose()


def state(db, chat_id=101):
    with db.get_session() as session:
        row = session.get(ClientArchive, chat_id)
        return None if row is None else (row.archived, row.version, row.updated_at)


def event(start, *, owner="101", title="Клиент записан: Synthetic"):
    return {"id": "synthetic", "status": "confirmed", "summary": title,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
            "extendedProperties": {"private": {"telegram_chat_id": owner}}}


@pytest.mark.parametrize("now,expected", [
    (NOW, (2030, 3, 31)),
    (DEFAULT_TIMEZONE.localize(dt.datetime(2030, 4, 30, 12)), (2030, 2, 28)),
    (DEFAULT_TIMEZONE.localize(dt.datetime(2032, 4, 30, 12)), (2032, 2, 29)),
    (DEFAULT_TIMEZONE.localize(dt.datetime(2030, 1, 31, 12)), (2029, 11, 30)),
])
def test_two_calendar_months_handles_month_ends_and_year(now, expected):
    result = auto.inactivity_cutoff(now)
    assert (result.year, result.month, result.day) == expected
    assert result.hour == 12 and result.utcoffset() == dt.timedelta(hours=3)


@pytest.mark.asyncio
async def test_old_inactive_profile_archives_once_without_other_changes(case):
    with case.db.get_session() as session, session.begin():
        session.add(BlockedUser(chat_id=101, blocked_by=1001))
    assert await case.service.scan(now=NOW) == 1
    first = state(case.db)
    assert first[0] == 1
    assert await case.service.scan(now=NOW) == 0
    assert state(case.db) == first
    assert state(case.db, 1001) is None
    with case.db.get_session() as session:
        assert session.get(Client, 101).name == "Synthetic"
        assert session.get(BlockedUser, 101) is not None
    params = case.read.await_args.args[0]
    assert params["singleEvents"] is False and "timeMax" not in params
    assert "description" not in params["fields"]
    assert case.read.await_args.kwargs["max_pages"] == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["recent", "future", "distant", "master", "malformed", "other", "alter", "cancelled", "old"])
async def test_calendar_activity_ownership_and_unknown_times(case, kind):
    dates = {"recent": NOW - dt.timedelta(days=20), "future": NOW + dt.timedelta(days=1),
             "distant": NOW + dt.timedelta(days=800), "old": NOW - dt.timedelta(days=150)}
    item = event(dates.get(kind, NOW))
    if kind == "master":
        item = event(NOW - dt.timedelta(days=500))
        item["recurrence"] = ["RRULE:FREQ=WEEKLY"]
    elif kind == "malformed":
        item["start"] = {"date": "2030-05-31"}
    elif kind == "other":
        item["extendedProperties"]["private"]["telegram_chat_id"] = "999"
    elif kind == "alter":
        item["summary"] = "Alter: Synthetic"
    elif kind == "cancelled":
        item["status"] = "cancelled"
    case.read.return_value = [item]
    protected = kind in {"recent", "future", "distant", "master", "malformed"}
    assert await case.service.scan(now=NOW) == (0 if protected else 1)
    assert state(case.db)[0] == (0 if protected else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["rule", "reschedule", "recurring", "pause", "history", "recent-booking", "recent-profile", "confirmed", "record"])
async def test_local_guards_are_not_inactivity(case, guard):
    with case.db.get_session() as session, session.begin():
        if guard == "rule":
            session.add(RecurringBooking(chat_id=101, day_of_week=1, time="11:00"))
        elif guard == "reschedule":
            session.add(PendingReschedule(chat_id=101, payload="{}"))
        elif guard == "recurring":
            session.add(PendingRecurringOperation(chat_id=101, kind="cancellation", payload="{}"))
        elif guard == "pause":
            session.add(RecurringPause(chat_id=101, rule_id=1, rule_day=1, rule_time="12:00",
                from_on="2030-01-01", resume_on="2030-06-01", operation="x", phase="paused", payload="{}"))
        elif guard == "history":
            session.add(MeetingHistoryChange(operation_id="pending", meeting_id="b" * 32, chat_id=101,
                action="booked", phase="pending", actor="client", payload="{}", created_at=OLD, sequence=1))
        elif guard == "recent-booking":
            session.add(AppointmentActivity(key="new-booking", chat_id=101, action="booked", created_at=int(NOW.timestamp())))
        elif guard == "recent-profile":
            session.get(MeetingHistoryProfile, 101).created_at = int(NOW.timestamp())
        elif guard == "confirmed":
            session.add(MeetingHistoryChange(operation_id="done", meeting_id="b" * 32, chat_id=101,
                action="rescheduled", phase="applied", actor="client", payload="{}", created_at=OLD,
                confirmed_at=int(NOW.timestamp()), sequence=1))
        else:
            session.add(MeetingRecord(meeting_id="b" * 32, chat_id=101, calendar_key=settings.CALENDAR_ID,
                event_id="known-recent", start_iso=(NOW - dt.timedelta(days=2)).astimezone(dt.timezone.utc).isoformat(timespec="microseconds"),
                end_iso=(NOW - dt.timedelta(days=2) + dt.timedelta(hours=1)).astimezone(dt.timezone.utc).isoformat(timespec="microseconds"),
                recurring=0, state="scheduled", source="bot", actor="client", created_at=OLD, updated_at=OLD))
    assert await case.service.scan(now=NOW) == 0
    assert state(case.db)[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancelled", "profile-edit"])
async def test_cancellation_and_profile_edits_do_not_reset_inactivity(case, action):
    with case.db.get_session() as session, session.begin():
        if action == "cancelled":
            session.add(AppointmentActivity(key="cancel", chat_id=101, action="cancelled", created_at=int(NOW.timestamp())))
        else:
            session.get(Client, 101).name = "New display name"
    assert await case.service.scan(now=NOW) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("has_old_activity", [True, False])
async def test_legacy_import_epoch_is_not_registration_but_unknown_history_gets_grace(case, has_old_activity):
    with case.db.get_session() as session, session.begin():
        profile = session.get(MeetingHistoryProfile, 101)
        profile.created_at, profile.legacy_import_allowed = int(NOW.timestamp()), 1
        if has_old_activity:
            session.add(AppointmentActivity(key="known-old", chat_id=101, action="booked", created_at=OLD))
    assert await case.service.scan(now=NOW) == int(has_old_activity)


@pytest.mark.asyncio
async def test_delete_and_recreate_during_calendar_read_does_not_archive_new_profile(case, monkeypatch):
    from appointment_bot.repositories import ClientRepository

    monkeypatch.setattr(meeting_history, "_now", lambda value=None: NOW if value is None else value)
    async def changed(*_a, **_k):
        with case.db.get_session() as session:
            repository = ClientRepository(session)
            assert repository.delete_all_user_data(101)
            assert repository.save(Client(chat_id=101, name="Recreated"))
        return []
    case.read.side_effect = changed
    assert await case.service.scan(now=NOW) == 0
    assert state(case.db)[0] == 0


@pytest.mark.asyncio
async def test_automatic_archive_invalidates_previously_prepared_manual_confirmation(case, monkeypatch):
    manual = ClientArchiveService(case.db)
    monkeypatch.setattr("appointment_bot.client_archive.time.time", lambda: OLD)
    previous = manual.snapshot(1001, 101)
    assert await case.service.scan(now=NOW) == 1
    with pytest.raises(ArchiveRejected):
        manual.set_archived(1001, previous, True)


@pytest.mark.asyncio
async def test_unknown_profile_grace_persists_across_restart_and_exact_boundary(case):
    with case.db.get_session() as session, session.begin():
        session.delete(session.get(MeetingHistoryProfile, 101))
    assert await case.service.scan(now=NOW) == 0
    assert state(case.db)[2] == int(NOW.timestamp())
    later = DEFAULT_TIMEZONE.localize(dt.datetime(2030, 7, 31, 12))
    assert await auto.ClientArchiveAutomation(case.db).scan(now=later - dt.timedelta(seconds=1)) == 0
    assert await auto.ClientArchiveAutomation(case.db).scan(now=later) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["transport", "shape", "element", "calendar-change"])
async def test_failed_or_changed_calendar_never_archives(case, monkeypatch, failure):
    if failure == "transport":
        case.read.side_effect = CalendarServiceError("PRIVATE_ERROR")
    elif failure == "shape":
        case.read.return_value = {}
    elif failure == "element":
        case.read.return_value = [None]
    else:
        async def changed(*_a, **_k):
            monkeypatch.setattr(settings, "CALENDAR_ID", "changed")
            return []
        case.read.side_effect = changed
    with pytest.raises((CalendarServiceError, ArchiveRejected)):
        await case.service.scan(now=NOW)
    assert state(case.db) is None


@pytest.mark.asyncio
async def test_booking_during_calendar_read_wins_over_old_empty_calendar(case):
    async def changed(*_a, **_k):
        with case.db.get_session() as session, session.begin():
            session.add(AppointmentActivity(key="concurrent", chat_id=101, action="booked", created_at=int(NOW.timestamp())))
        return []
    case.read.side_effect = changed
    assert await case.service.scan(now=NOW) == 0
    assert state(case.db)[0] == 0


@pytest.mark.asyncio
async def test_manual_restore_invalidates_old_confirmation_and_receives_grace(case, monkeypatch):
    manual = ClientArchiveService(case.db)
    initial = manual.snapshot(1001, 101)
    # Use the same deterministic clock for manual and automatic transitions.
    monkeypatch.setattr("appointment_bot.client_archive.time.time", lambda: NOW.timestamp())
    archived = manual.set_archived(1001, initial, True)
    restored = manual.set_archived(1001, archived, False)
    assert await case.service.scan(now=NOW) == 0
    assert state(case.db)[1] == restored.version
    with pytest.raises(ArchiveRejected):
        manual.set_archived(1001, initial, True)


@pytest.mark.asyncio
async def test_batched_scan_reads_calendar_once_and_processes_every_page(case, monkeypatch):
    monkeypatch.setattr(auto, "BATCH_SIZE", 2)
    with case.db.get_session() as session, session.begin():
        for identity in range(201, 207):
            session.add(Client(chat_id=identity, name="Synthetic"))
            session.add(MeetingHistoryProfile(chat_id=identity, created_at=OLD, generation="a" * 32,
                                              legacy_import_allowed=0, revision=0))
    assert await case.service.scan(now=NOW) == 7
    case.read.assert_awaited_once()


@pytest.mark.asyncio
async def test_overlapping_scans_and_cancellation_do_not_duplicate_work(case):
    reached, release = asyncio.Event(), asyncio.Event()
    async def read(*_a, **_k):
        reached.set()
        await release.wait()
        return []
    case.read.side_effect = read
    task = asyncio.create_task(case.service.scan(now=NOW))
    await reached.wait()
    assert await case.service.scan(now=NOW) == 0
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state(case.db) is None and not case.service._lock.locked()
    release.set()
    assert await case.service.scan(now=NOW) == 1


@pytest.mark.asyncio
async def test_scheduler_failure_is_private_and_releases_deletion_guard(case, caplog):
    scheduler = SchedulerService(case.db, Mock())
    scheduler.client_archive_automation.scan = AsyncMock(side_effect=RuntimeError("PRIVATE_CLIENT_DATA"))
    assert await scheduler.archive_inactive_clients(NS()) is None
    assert scheduler._active_client_operations == 0
    assert "PRIVATE_CLIENT_DATA" not in caplog.text
    scheduler.client_archive_automation.scan.side_effect = None
    scheduler.client_archive_automation.scan.return_value = 1
    assert await scheduler.archive_inactive_clients(NS()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["client", "therapist", "recurring", "recovery", "rejected"])
async def test_confirmed_booking_restores_archive_but_failure_and_replay_do_not(booking_scenario, monkeypatch, kind):
    case = booking_scenario
    manual = ClientArchiveService(case.db)
    archived = manual.set_archived(1001, manual.snapshot(1001, 101), True)
    case.calendar.add_slot("one", days=3)
    slot = case.calendar.slot("one")
    options = {}
    if kind == "recurring":
        options["recurring_subscription_id"] = 17
    original_finish = meeting_history.finish
    if kind == "recovery":
        monkeypatch.setattr(meeting_history, "finish", Mock(side_effect=meeting_history.HistoryUnavailable("offline")))
    if kind == "rejected":
        case.calendar.events["one"]["etag"] = '"changed-after-selection"'
    service = BookingService(db=case.db)
    try:
        if kind == "therapist":
            scheduler = SchedulerService(case.db, service)
            available = await scheduler.admin_booking_options(1001, 101)
            result = (await scheduler.admin_book_appointment(1001, 101, available["client"], slot))["booked"]
        else:
            result = await service.book_appointment(101, "Synthetic", None, slot, **options)
    except CalendarServiceError:
        assert kind == "rejected"
        result = False
    if kind == "rejected":
        assert not result and state(case.db)[0] == 1
        assert not case.calendar.writes
        return
    assert result
    if kind == "recovery":
        assert state(case.db)[0] == 1
        monkeypatch.setattr(meeting_history, "finish", original_finish)
        await meeting_history.reconcile_pending_event(case.db, "one")
    assert state(case.db)[0] == 0
    assert state(case.db)[1] != archived.version
    with pytest.raises(ArchiveRejected):
        manual.set_archived(1001, archived, False)
    again = manual.set_archived(1001, manual.snapshot(1001, 101), True)
    # Reading an applied history marker must not undo a later manual archive.
    meeting_history.reconcile_event(case.db, 101, deepcopy(case.calendar.events["one"]))
    assert state(case.db)[0] == 1 and state(case.db)[1] == again.version
    assert len(case.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "reschedule"])
async def test_cancellation_does_not_restore_but_confirmed_transfer_does(booking_scenario, action):
    case = booking_scenario
    service = BookingService(db=case.db)
    case.calendar.add_slot("one", days=3)
    assert await service.book_appointment(101, "Synthetic", None, case.calendar.slot("one"))
    manual = ClientArchiveService(case.db)
    original = manual.set_archived(1001, manual.snapshot(1001, 101), True)
    if action == "cancel":
        assert await service.cancel_appointment("one", 101)
        assert state(case.db)[0:2] == (1, original.version)
    else:
        case.calendar.add_slot("two", days=4)
        result = await case.reschedule.start(101, deepcopy(case.calendar.events["one"]), case.calendar.slot("two"))
        assert result.status == "success"
        assert state(case.db)[0] == 0


def test_archive_job_runs_only_on_monday_morning_without_startup_scan():
    from appointment_bot.admin_alerts import observed_job
    # Execute just the production registration with a real, stopped JobQueue:
    # no application startup, database migration, credentials or polling.
    from telegram.ext import JobQueue

    tree = ast.parse((Path(__file__).parents[1] / "appointment_bot" / "main.py").read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and any(keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
                     and keyword.value.value == "client_archive_scan" for keyword in node.keywords)]
    assert len(calls) == 1
    queue, service = JobQueue(), NS(archive_inactive_clients=AsyncMock())
    expression = ast.Expression(body=calls[0])
    job = eval(compile(expression, "archive-job-registration", "eval"), {
        "job_queue": queue, "scheduler_service": service, "datetime": dt, "DEFAULT_TIMEZONE": DEFAULT_TIMEZONE,
        "observed_job": observed_job,
    })
    first = job.job.trigger.get_next_fire_time(None, DEFAULT_TIMEZONE.localize(dt.datetime(2030, 5, 31, 12)))
    second = job.job.trigger.get_next_fire_time(first, first)
    assert first.weekday() == 0 and first.hour == 6 and first.utcoffset() == dt.timedelta(hours=3)
    assert second - first == dt.timedelta(days=7)
    assert job.job.max_instances == 1 and job.job.coalesce
    service.archive_inactive_clients.assert_not_awaited()
