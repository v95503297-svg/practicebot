"""History privacy/lifetime integration uses only synthetic isolated databases."""

import asyncio
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot.client_admin import ClientAdminRepository, ClientDeletionBusyError
from appointment_bot.config import settings
from appointment_bot.database_models import (
    Client, ClientArchive, MeetingHistoryChange, MeetingHistoryProfile, MeetingRecord,
)
from appointment_bot.repositories import ClientRepository, DatabaseOperationError
from appointment_bot.scheduler import SchedulerService


def seed_history(db, chat_id, *, pending=False):
    identity = f"{chat_id:032x}"
    with db.get_session() as session:
        if session.get(MeetingHistoryProfile, chat_id) is None:
            session.add(MeetingHistoryProfile(chat_id=chat_id, legacy_import_allowed=1,
                                             created_at=1, generation=identity))
        session.add(MeetingRecord(
            meeting_id=identity, chat_id=chat_id, calendar_key=settings.CALENDAR_ID,
            event_id=f"synthetic-{chat_id}", start_iso="2020-01-01T09:00:00.000000+00:00",
            end_iso="2020-01-01T10:00:00.000000+00:00", identity=None,
            recurring=0, state="scheduled", source="native", actor="client",
            reason=None, created_at=1, updated_at=1,
        ))
        session.add(MeetingHistoryChange(
            operation_id=f"synthetic-history-{chat_id}", meeting_id=identity,
            chat_id=chat_id, action="booked", phase="pending" if pending else "applied",
            actor="client", actor_id=chat_id, reason=None, payload="{}",
            created_at=1, confirmed_at=None if pending else 1, sequence=1,
        ))
        session.commit()


def counts(db, chat_id):
    with db.get_session() as session:
        return tuple(session.query(model).filter_by(chat_id=chat_id).count()
                     for model in (MeetingHistoryChange, MeetingRecord, MeetingHistoryProfile, Client))


@pytest.mark.parametrize("mode", ["self", "admin", "all"])
def test_profile_deletion_removes_history_and_import_epoch_atomically(booking_scenario, mode):
    db = booking_scenario.db
    for chat_id in (101, 202):
        seed_history(db, chat_id)
    with db.get_session() as session:
        if mode == "self":
            assert ClientRepository(session).delete_all_user_data(101)
        else:
            repository = ClientAdminRepository(session)
            expected = repository.snapshot(None if mode == "all" else 101)
            session.rollback()  # Repository owns a fresh BEGIN IMMEDIATE.
            assert repository.delete_confirmed(expected)
    assert counts(db, 101) == (0, 0, 0, 0)
    assert counts(db, 202) == ((0, 0, 0, 0) if mode == "all" else (1, 1, 1, 1))


@pytest.mark.parametrize("mode", ["self", "admin"])
def test_unresolved_history_write_blocks_profile_deletion(booking_scenario, mode):
    db = booking_scenario.db
    seed_history(db, 101, pending=True)
    with db.get_session() as session:
        if mode == "self":
            with pytest.raises(DatabaseOperationError, match="проверки"):
                ClientRepository(session).delete_all_user_data(101)
        else:
            with pytest.raises(ClientDeletionBusyError, match="проверки"):
                ClientAdminRepository(session).ensure_idle_broadcasts()
    assert counts(db, 101) == (1, 1, 1, 1)


def test_archiving_and_legacy_log_retention_do_not_erase_meeting_history(booking_scenario):
    from appointment_bot.appointment_history import cleanup

    db = booking_scenario.db
    seed_history(db, 101)
    with db.get_session() as session:
        session.add(ClientArchive(chat_id=101, archived=1, version="a" * 32,
                                  updated_at=int(time.time()), updated_by=settings.ADMIN_IDS[0]))
        session.commit()
    cleanup(db)
    assert counts(db, 101) == (1, 1, 1, 1)


def test_re_registration_gets_new_import_epoch_not_legacy_permission(booking_scenario):
    db = booking_scenario.db
    seed_history(db, 101)
    with db.get_session() as session:
        assert ClientRepository(session).delete_all_user_data(101)
        assert ClientRepository(session).save(Client(chat_id=101, name="Synthetic re-registration"))
    with db.get_session() as session:
        epoch = session.get(MeetingHistoryProfile, 101)
        assert epoch.legacy_import_allowed == 0
        assert epoch.created_at > 1
    assert counts(db, 101) == (0, 0, 1, 1)


@pytest.mark.asyncio
async def test_history_recovery_is_bounded_fair_and_skips_in_flight_writes(booking_scenario, monkeypatch):
    from appointment_bot import meeting_history

    scheduler = SchedulerService(booking_scenario.db, booking_scenario.booking)
    ticks = SimpleNamespace(now=1000)
    monkeypatch.setattr("appointment_bot.scheduler.time.monotonic", lambda: ticks.now)
    candidates = [(f"{index:03d}", f"event-{index}", 101 if index == 0 else 202)
                  for index in range(25)]
    calls = []

    def batch(db, *, after=None, limit=10):
        assert limit == 10
        calls.append(after)
        return tuple(row for row in candidates if after is None or row[0] > after)[:limit]

    repair = AsyncMock(side_effect=DatabaseOperationError("PRIVATE-CONTENT"))
    monkeypatch.setattr(meeting_history, "pending_event_batch", batch)
    monkeypatch.setattr(meeting_history, "reconcile_pending_event", repair)
    lock = booking_scenario.booking._get_user_operation_lock(101)
    await lock.acquire()
    try:
        await scheduler._recover_meeting_history()
        assert repair.await_count == 9
        assert scheduler._history_recovery_cursor == "009"
        await scheduler._recover_meeting_history()
        assert repair.await_count == 9  # Same minute doesn't repeat scans.
    finally:
        lock.release()
    ticks.now += 61
    await scheduler._recover_meeting_history()
    ticks.now += 61
    await scheduler._recover_meeting_history()
    assert scheduler._history_recovery_cursor == "024"
    assert repair.await_args.args == (booking_scenario.db, "event-24")
    ticks.now += 61
    await scheduler._recover_meeting_history()
    assert calls[-2:] == ["024", None]
    assert scheduler._history_recovery_cursor == "009"


@pytest.mark.asyncio
async def test_cancelled_history_recovery_keeps_cursor_and_releases_client_lock(booking_scenario, monkeypatch):
    from appointment_bot import meeting_history

    scheduler = SchedulerService(booking_scenario.db, booking_scenario.booking)
    monkeypatch.setattr(meeting_history, "pending_event_batch", lambda *a, **kw: (("op", "event", 101),))
    monkeypatch.setattr(meeting_history, "reconcile_pending_event", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await scheduler._recover_meeting_history()
    assert scheduler._history_recovery_cursor is None
    assert scheduler._last_history_recovery is None
    assert not scheduler._history_recovery_lock.locked()
    assert not booking_scenario.booking._get_user_operation_lock(101).locked()


@pytest.mark.asyncio
async def test_history_recovery_has_whole_batch_time_budget(booking_scenario, monkeypatch):
    from appointment_bot import meeting_history

    scheduler = SchedulerService(booking_scenario.db, booking_scenario.booking)
    ticks = SimpleNamespace(now=1000)
    monkeypatch.setattr("appointment_bot.scheduler.time.monotonic", lambda: ticks.now)
    monkeypatch.setattr(meeting_history, "pending_event_batch",
                        lambda *a, **kw: tuple((str(i), str(i), 101) for i in range(10)))

    async def repair(*args):
        ticks.now += 6

    repair_mock = AsyncMock(side_effect=repair)
    monkeypatch.setattr(meeting_history, "reconcile_pending_event", repair_mock)
    await scheduler._recover_meeting_history()
    assert repair_mock.await_count == 3
    assert scheduler._history_recovery_cursor == "2"


@pytest.mark.asyncio
@pytest.mark.parametrize("get_fails", [False, True], ids=["later-booking-confirmed", "calendar-unavailable"])
async def test_recovery_settles_requested_intent_not_another_clients_current_marker(
        booking_scenario, monkeypatch, get_fails):
    from appointment_bot import meeting_history
    from appointment_bot.google_calendar_client import CalendarUnavailableError

    case = booking_scenario
    free = case.calendar.add_slot("shared-slot", days=2)
    orphan_operation = "a" * 64
    proposed = {
        **deepcopy(free), "summary": "Клиент записан (Synthetic first client)",
        "extendedProperties": {"private": {
            "telegram_chat_id": "101", "meeting_history_operation": orphan_operation,
        }},
    }
    # Process stopped after persisting its intent, before any Calendar write.
    meeting_history.prepare(case.db, orphan_operation, 101, "booked", after=proposed,
                            actor="client", actor_id=101)
    assert not case.calendar.writes

    # The slot is still genuinely free, so another client's booking succeeds.
    assert await case.booking.book_appointment(202, "Synthetic second client", None, case.calendar.slot(free))
    current_event = deepcopy(case.calendar.events["shared-slot"])
    current_operation = current_event["extendedProperties"]["private"][meeting_history.MARKER]
    writes_before = deepcopy(case.calendar.writes)
    with case.db.get_session() as session:
        assert session.get(MeetingHistoryChange, orphan_operation).phase == "pending"
        current = session.get(MeetingHistoryChange, current_operation)
        assert current.phase == "applied" and current.chat_id == 202
        current_meeting_id = current.meeting_id

    reader = (AsyncMock(side_effect=CalendarUnavailableError("Synthetic unavailable Calendar")) if get_fails
              else AsyncMock(wraps=meeting_history.calendar.get_event))
    monkeypatch.setattr(meeting_history.calendar, "get_event", reader)
    scheduler = SchedulerService(case.db, case.booking)
    await scheduler._recover_meeting_history()

    reader.assert_awaited_once_with("shared-slot")
    with case.db.get_session() as session:
        orphan = session.get(MeetingHistoryChange, orphan_operation)
        orphan_meeting = session.get(MeetingRecord, orphan.meeting_id)
        assert orphan.phase == ("pending" if get_fails else "aborted")
        assert orphan_meeting.state == ("pending" if get_fails else "uncertain")
        assert session.get(MeetingHistoryChange, current_operation).phase == "applied"
        assert session.get(MeetingRecord, current_meeting_id).state == "scheduled"
        assert session.get(MeetingRecord, current_meeting_id).chat_id == 202
    assert case.calendar.events["shared-slot"] == current_event
    assert case.calendar.writes == writes_before
