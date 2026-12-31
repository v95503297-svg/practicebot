"""Adversarial journal, ownership and clock boundaries for recurring cancellation."""

import asyncio
import datetime as dt
import json
import pytest

from appointment_bot import google_calendar_services as calendar, recurring_cancellation, services
from appointment_bot.database_models import (
    NotificationOutbox, PendingRecurringOperation, PendingReschedule, RecurringBooking,
    RecurringBookingSkip, RecurringPause,
)
from appointment_bot.recurring_cancellation import RecurringCancellationService
from appointment_bot.repositories import DatabaseOperationError
from test_booking_lead_time import frozen_module
from test_recurring_cancellation import seed


async def leave_intent(case, monkeypatch, *, existing_skip=False):
    source, skip_key = seed(case, existing_skip=existing_skip)
    original = RecurringCancellationService.resume

    async def stop(*args):
        raise asyncio.CancelledError()

    monkeypatch.setattr(RecurringCancellationService, "resume", stop)
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101)
    monkeypatch.setattr(RecurringCancellationService, "resume", original)
    return source, skip_key, RecurringCancellationService(case.db, case.booking)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("version", True), ("chat_id", 101.0), ("skip", [1, "2030-01-01", "extra"]),
    ("subscription_id", "1"), ("admin", True), ("reason", ["text"]), ("reason", "x" * 501),
    ("reason", "spaced   reason"), ("client", {"chat_id": 101}), ("reserved_intervals", []),
    ("source.id", 101), ("source.etag", ["etag"]), ("phase", ["release"]),
])
async def test_corrupt_journal_fails_before_calendar_and_retains_skip(booking_scenario, monkeypatch, field, value):
    case = booking_scenario
    _, skip_key, service = await leave_intent(case, monkeypatch)
    with case.db.get_session() as session:
        row = session.get(PendingRecurringOperation, 101)
        data = json.loads(row.payload)
        if "." in field:
            parent, key = field.split(".")
            data[parent][key] = value
        else:
            data[field] = value
        row.payload = json.dumps(data)
        session.commit()
        saved = row.payload
    reads = len(case.calendar.requests)
    with pytest.raises(DatabaseOperationError):
        await service.resume(101)
    assert len(case.calendar.requests) == reads
    assert not case.calendar.writes
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101).payload == saved
        assert session.get(RecurringBookingSkip, skip_key)
        assert not session.query(NotificationOutbox).count()


@pytest.mark.asyncio
async def test_journal_cannot_reassert_another_clients_skip(booking_scenario, monkeypatch):
    case = booking_scenario
    _, skip_key, service = await leave_intent(case, monkeypatch)
    with case.db.get_session() as session:
        session.add(RecurringBooking(id=99, chat_id=202, day_of_week=1, time="11:00"))
        row = session.get(PendingRecurringOperation, 101)
        data = json.loads(row.payload)
        data["skip"][0] = data["subscription_id"] = 99
        row.payload = json.dumps(data)
        session.commit()
    reads = len(case.calendar.requests)
    with pytest.raises(DatabaseOperationError):
        await service.resume(101)
    assert len(case.calendar.requests) == reads
    with case.db.get_session() as session:
        assert not session.get(RecurringBookingSkip, (99, skip_key[1]))
        assert session.get(RecurringBookingSkip, skip_key)


def add_foreign_lock(db, guard, source, skip_key):
    with db.get_session() as session:
        if guard == "transfer":
            session.add(PendingReschedule(chat_id=101, payload="{}"))
        else:
            date = dt.datetime.fromisoformat(source["start"]["dateTime"]).date()
            session.add(RecurringPause(chat_id=101, rule_id=skip_key[0], rule_day=date.weekday(), rule_time="12:00",
                                       from_on=date.isoformat(), resume_on=(date + dt.timedelta(days=7)).isoformat(),
                                       operation="synthetic-pause", phase="releasing", payload="{}"))
        session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["transfer", "pause"])
@pytest.mark.parametrize("during_read", [False, True])
async def test_recovery_defers_to_foreign_journal_without_discarding_intent(booking_scenario, monkeypatch, guard, during_read):
    case = booking_scenario
    source, skip_key, service = await leave_intent(case, monkeypatch)
    original = calendar.get_event
    if during_read:
        async def interleaved(identity):
            result = await original(identity)
            add_foreign_lock(case.db, guard, source, skip_key)
            return result

        monkeypatch.setattr(calendar, "get_event", interleaved)
    else:
        add_foreign_lock(case.db, guard, source, skip_key)
    reads = len(case.calendar.requests)
    with pytest.raises(DatabaseOperationError):
        await service.resume(101)
    assert len(case.calendar.requests) == reads + int(during_read)
    assert not case.calendar.writes
    assert case.calendar.events[source["id"]] == source
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101)
        assert session.get(RecurringBookingSkip, skip_key)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_skip", [False, True])
async def test_recovery_does_not_release_session_after_it_started(booking_scenario, monkeypatch, existing_skip):
    case = booking_scenario
    source, skip_key, service = await leave_intent(case, monkeypatch, existing_skip=existing_skip)
    started = dt.datetime.fromisoformat(source["start"]["dateTime"])
    monkeypatch.setattr(recurring_cancellation, "dt", frozen_module(started))
    monkeypatch.setattr(services, "datetime", frozen_module(started))
    assert not await service.resume(101)
    assert not case.calendar.writes
    assert case.calendar.events[source["id"]] == source
    with case.db.get_session() as session:
        assert (session.get(RecurringBookingSkip, skip_key) is not None) == existing_skip
        assert session.get(PendingRecurringOperation, 101) is None
        assert session.query(NotificationOutbox).filter_by(recipient_id=101).count() == 1


@pytest.mark.asyncio
async def test_recovery_refreshes_etag_when_only_server_version_changed(booking_scenario, monkeypatch):
    case = booking_scenario
    source, skip_key, service = await leave_intent(case, monkeypatch)
    case.calendar.events[source["id"]]["etag"] = '"refreshed-version"'
    assert await service.resume(101)
    assert len(case.calendar.writes) == 1  # Fake server requires its fresh ETag.
    with case.db.get_session() as session:
        assert session.get(RecurringBookingSkip, skip_key)
        assert session.get(PendingRecurringOperation, 101) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cancellation", "replacement"])
async def test_new_cancellation_cannot_take_over_existing_other_operation(booking_scenario, kind):
    case = booking_scenario
    source, skip_key = seed(case)
    with case.db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=101, kind=kind, payload="{}"))
        session.commit()
    reads = len(case.calendar.requests)
    with pytest.raises(DatabaseOperationError):
        await case.booking.cancel_appointment(source["id"], 101)
    assert len(case.calendar.requests) == reads
    assert not case.calendar.writes
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101).payload == "{}"
        assert session.get(RecurringBookingSkip, skip_key) is None


@pytest.mark.asyncio
async def test_wrong_operation_replaces_cancellation_row_during_read_without_mutation(booking_scenario, monkeypatch):
    case = booking_scenario
    source, skip_key, service = await leave_intent(case, monkeypatch)
    original = calendar.get_event

    async def interleaved(identity):
        result = await original(identity)
        with case.db.get_session() as session:
            row = session.get(PendingRecurringOperation, 101)
            row.kind = "replacement"
            row.payload = json.dumps({"version": 1, "chat_id": 101, "phase": "claim", "operation": "different"})
            session.commit()
        return result

    monkeypatch.setattr(calendar, "get_event", interleaved)
    with pytest.raises(DatabaseOperationError):
        await service.resume(101)
    assert not case.calendar.writes
    assert case.calendar.events[source["id"]] == source
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101).kind == "replacement"
        assert session.get(RecurringBookingSkip, skip_key)


@pytest.mark.asyncio
async def test_initial_confirmation_reports_unchanged_source_as_conflict(booking_scenario, monkeypatch):
    case = booking_scenario
    source, skip_key = seed(case)
    original = calendar.get_event
    reads = 0

    async def changed_source(identity):
        nonlocal reads
        reads += 1
        if reads == 2:
            case.calendar.events[identity]["description"] = "External edit after confirmation"
        return await original(identity)

    monkeypatch.setattr(calendar, "get_event", changed_source)
    with pytest.raises(calendar.CalendarConflictError, match="Бот не отменял"):
        await case.booking.cancel_appointment(source["id"], 101, expected_etag=source["etag"])
    assert not case.calendar.writes
    assert case.calendar.events[source["id"]]["description"] == "External edit after confirmation"
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is None
        assert session.get(RecurringBookingSkip, skip_key) is None
        assert session.query(NotificationOutbox).filter_by(recipient_id=101).count() == 1
