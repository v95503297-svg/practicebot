"""Admin reconciliation on real SQLite and a deny-network synthetic Calendar."""

import asyncio
import datetime as dt
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from appointment_bot import google_calendar_services as calendar
from appointment_bot.client_admin import ClientAdminRepository
from appointment_bot.client_card import check_access
from appointment_bot.database_models import AppointmentActivity, Client, NotificationOutbox, PendingRecurringOperation, PendingReschedule, RecurringBookingSkip
from appointment_bot.notifications import NotificationService
from appointment_bot.operation_review import OperationReviewRejected
from appointment_bot.recurring_cancellation import RecurringCancellationPending
from appointment_bot.repositories import DatabaseOperationError
from appointment_bot.rescheduling import owned
from appointment_bot.scheduler import SchedulerService
from test_recurring_cancellation import seed
from test_recurring_replacement_recovery import seed as seed_replacement


def setup(case):
    case.booking.notifications = NotificationService(case.db)
    service = SchedulerService(case.db, case.booking, notifications=case.booking.notifications)
    client = check_access(case.db, 1001, 101)["client"]
    return service, client


async def cancel_review(case, *, restore=False, existing_skip=False):
    source, skip = seed(case, existing_skip=existing_skip)
    service, client = setup(case)
    case.calendar.interrupt_after_write_id = source["id"]
    with pytest.raises(asyncio.CancelledError):
        await case.recurring.cancel_appointment(source["id"], 101, cancellation_reason="заболел")
    case.calendar.events[source["id"]]["summary"] = "Externally changed event"
    with pytest.raises(RecurringCancellationPending):
        await service.recurring_cancellations.resume(101)
    if restore:
        case.calendar.events[source["id"]] = deepcopy(source)
    case.calendar.writes.clear()
    return service, client, source, skip


async def preview(service, client):
    return await service.review_client_operation(1001, 101, client)


async def accept(service, client, proposal):
    return await service.review_client_operation(1001, 101, client, confirmation=proposal)


@pytest.mark.asyncio
@pytest.mark.parametrize("restore,existing_skip", [(False, False), (True, False), (True, True)])
async def test_cancel_review_preserves_calendar_settles_skip_and_delivers_reason(booking_scenario, restore, existing_skip):
    case = booking_scenario
    service, client, source, skip = await cancel_review(case, restore=restore, existing_skip=existing_skip)
    actual = deepcopy(case.calendar.events)
    proposal = await preview(service, client)
    restarted = SchedulerService(case.db, case.booking)
    await accept(restarted, client, proposal)
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is None
        assert (session.get(RecurringBookingSkip, skip) is not None) == (not restore or existing_skip)
        assert session.query(AppointmentActivity).filter_by(action="cancelled").count() == int(not restore)
        delivered = session.query(NotificationOutbox).filter(NotificationOutbox.key.like("operation-review:%")).all()
        assert len(delivered) == 2
        assert "заболел" in next(item.text for item in delivered if item.recipient_id == 1001)
        ClientAdminRepository(session).ensure_idle_broadcasts()
    assert case.calendar.events == actual
    assert not case.calendar.writes
    with pytest.raises(OperationReviewRejected):
        await accept(restarted, client, proposal)
    assert not case.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["etag", "description", "profile", "journal"])
async def test_stale_confirmation_cannot_accept_changed_state(booking_scenario, change):
    case = booking_scenario
    service, client, source, skip = await cancel_review(case)
    proposal = await preview(service, client)
    if change in {"etag", "description"}:
        case.calendar.events[source["id"]][change] = "External later value"
    else:
        with case.db.get_session() as session:
            if change == "profile":
                session.get(Client, 101).name = "Changed profile"
            else:
                row = session.get(PendingRecurringOperation, 101)
                value = json.loads(row.payload)
                value["operation"] = "a" * 32
                row.payload = json.dumps(value)
            session.commit()
    with pytest.raises((DatabaseOperationError, ValueError)):
        await accept(service, client, proposal)
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is not None
        assert not session.query(NotificationOutbox).filter(NotificationOutbox.key.like("operation-review:%")).count()
    assert not case.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["read", "enqueue", "commit"])
async def test_failure_keeps_journal_skip_and_atomic_outbox(booking_scenario, monkeypatch, failure):
    case = booking_scenario
    service, client, source, skip = await cancel_review(case, restore=True)
    proposal = await preview(service, client)
    original = Session.commit
    with monkeypatch.context() as patch:
        if failure == "read":
            patch.setattr(calendar, "get_event", AsyncMock(side_effect=calendar.CalendarUnavailableError("synthetic outage")))
        elif failure == "enqueue":
            patch.setattr(case.booking.notifications, "enqueue", lambda *a, **k: (_ for _ in ()).throw(DatabaseOperationError("synthetic outbox failure")))
        else:
            patch.setattr(Session, "commit", lambda *a: (_ for _ in ()).throw(OperationalError("synthetic", {}, RuntimeError())))
        with pytest.raises((DatabaseOperationError, OperationalError, calendar.CalendarServiceError)):
            await accept(service, client, proposal)
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is not None
        assert session.get(RecurringBookingSkip, skip) is not None
        assert not session.query(NotificationOutbox).filter(NotificationOutbox.key.like("operation-review:%")).count()
    assert Session.commit == original
    await accept(service, client, await preview(service, client))
    assert not case.calendar.writes


@pytest.mark.asyncio
async def test_unauthorized_or_malformed_review_does_no_calendar_reads(booking_scenario, monkeypatch):
    case = booking_scenario
    service, client, _, _ = await cancel_review(case)
    reader = AsyncMock(side_effect=AssertionError("must not read Calendar"))
    monkeypatch.setattr(calendar, "get_event", reader)
    with pytest.raises(ValueError):
        await service.review_client_operation(202, 101, client)
    with case.db.get_session() as session:
        session.get(PendingRecurringOperation, 101).payload = '{"phase":"review"}'
        session.commit()
    with pytest.raises(DatabaseOperationError):
        await preview(service, client)
    reader.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_cannot_discard_a_reschedule_with_inconsistent_release_body(booking_scenario, monkeypatch):
    case = booking_scenario
    source, _ = seed(case)
    service, client = setup(case)
    target = case.calendar.add_slot("review-target", days=4)
    case.calendar.interrupt_after_write_id = target["id"]
    with pytest.raises(asyncio.CancelledError):
        await service.rescheduling.start(101, source, case.calendar.slot(target))
    with case.db.get_session() as session:
        row = session.get(PendingReschedule, 101)
        data = json.loads(row.payload)
        data["phase"] = "review"
        data["released"]["extendedProperties"]["private"]["telegram_chat_id"] = "202"
        payload = row.payload = json.dumps(data)
        session.commit()
    before = deepcopy(case.calendar.events), deepcopy(case.calendar.writes)
    reader = AsyncMock(side_effect=AssertionError("must not read Calendar"))
    monkeypatch.setattr(calendar, "get_event", reader)
    with pytest.raises(DatabaseOperationError, match="Журнал переноса"):
        await preview(service, client)
    reader.assert_not_awaited()
    assert (case.calendar.events, case.calendar.writes) == before
    with case.db.get_session() as session:
        assert session.get(PendingReschedule, 101).payload == payload
        assert not session.query(NotificationOutbox).filter(NotificationOutbox.key.like("operation-review:%")).count()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["new_only", "both", "both_source_moved", "neither"])
async def test_reschedule_review_preserves_observed_meetings_and_correct_history(booking_scenario, monkeypatch, mode):
    case = booking_scenario
    source, skip = seed(case)
    service, client = setup(case)
    target = case.calendar.add_slot("move-target", days=4)
    case.calendar.interrupt_after_write_id = target["id"]
    with pytest.raises(asyncio.CancelledError):
        await service.rescheduling.start(101, source, case.calendar.slot(target))
    case.calendar.events[target["id"]]["summary"] = "Intervening edit"
    assert (await service.rescheduling.resume(101)).status == "review"
    with case.db.get_session() as session:
        data = json.loads(session.get(PendingReschedule, 101).payload)
    case.calendar.events[target["id"]] = {**deepcopy(data["booking"]), "id": target["id"], "etag": '"reviewed-target"'}
    if mode in {"new_only", "neither"}:
        del case.calendar.events[source["id"]]
    if mode == "neither":
        del case.calendar.events[target["id"]]
    if mode == "both_source_moved":
        moved = case.calendar.add_slot("temporary-third", days=5, hour=15)
        case.calendar.events[source["id"]].update(start=moved["start"], end=moved["end"])
        del case.calendar.events["temporary-third"]
    actual = deepcopy(case.calendar.events)
    case.calendar.writes.clear()
    proposal = await preview(service, client)
    assert proposal["retained"] == {"new_only": 1, "both": 2, "both_source_moved": 2, "neither": 0}[mode]
    await accept(service, client, proposal)
    assert case.calendar.events == actual and not case.calendar.writes
    with case.db.get_session() as session:
        assert session.get(PendingReschedule, 101) is None
        assert (session.get(RecurringBookingSkip, skip) is not None) == (mode != "both")
        counts = {action: session.query(AppointmentActivity).filter_by(action=action).count()
                  for action in ("rescheduled", "booked", "cancelled")}
        assert counts == {"new_only": {"rescheduled": 1, "booked": 0, "cancelled": 0},
                          "both": {"rescheduled": 0, "booked": 1, "cancelled": 0},
                          "both_source_moved": {"rescheduled": 1, "booked": 1, "cancelled": 0},
                          "neither": {"rescheduled": 0, "booked": 0, "cancelled": 1}}[mode]


@pytest.mark.asyncio
async def test_partial_replacement_review_preserves_rule_and_foreign_rebooked_slot(booking_scenario):
    case = booking_scenario
    old_rule, arguments = await seed_replacement(case, old_count=2, manual_count=1)
    service, client = setup(case)
    case.calendar.interrupt_after_write_id = "old-1"
    with pytest.raises(asyncio.CancelledError):
        await service._recurring.replacements.start(**arguments)
    case.calendar.events["old-1"]["summary"] = "External event"
    assert (await service._recurring.replacements.resume(101)).status == "review"
    # A durably released old-0 has a new owner. Review must never reread/alter it.
    case.calendar.events["old-0"].update(summary="Клиент записан (Other)",
        extendedProperties={"private": {"telegram_chat_id": "202"}})
    actual = deepcopy(case.calendar.events)
    case.calendar.writes.clear()
    await accept(service, client, await preview(service, client))
    with case.db.get_session() as session:
        assert session.get(PendingRecurringOperation, 101) is None
        assert session.query(AppointmentActivity).filter_by(action="cancelled").count() == 2
    assert case.calendar.events == actual and not case.calendar.writes
    assert owned(case.calendar.events["manual-0"], 101)


@pytest.mark.asyncio
@pytest.mark.parametrize("retimed", [False, True])
async def test_review_does_not_recreate_missing_or_retimed_replacement_target(booking_scenario, retimed):
    case = booking_scenario
    _, arguments = await seed_replacement(case, old_count=1, manual_count=0)
    service, client = setup(case)
    case.calendar.interrupt_after_write_id = "old-0"
    with pytest.raises(asyncio.CancelledError):
        await service._recurring.replacements.start(**arguments)
    original = deepcopy(case.calendar.events["new"])
    if retimed:
        changed = case.calendar.add_slot("third-time", days=4, hour=16)
        case.calendar.events["new"].update(start=changed["start"], end=changed["end"])
        del case.calendar.events["third-time"]
    else:
        del case.calendar.events["new"]
    assert (await service._recurring.replacements.resume(101)).status == "review"
    # The old occurrence is published again after the admin's external edit.
    case.calendar.add_slot("published-again", days=3, hour=13)
    case.calendar.writes.clear()
    await accept(service, client, await preview(service, client))
    await service.process_recurring_bookings(case.context)
    assert not case.calendar.writes
    assert case.calendar.events["published-again"]["summary"] == case.calendar.free_summary
