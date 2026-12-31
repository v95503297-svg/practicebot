"""Real backend actions against synthetic Calendar, never live appointments."""

from copy import deepcopy

import pytest

from appointment_bot import google_calendar_services as calendar, appointment_history
from appointment_bot.admin_booking import AdminBookingRejected
from appointment_bot.database_models import Client, BlockedUser, NotificationOutbox, PendingRecurringOperation, RecurringBooking, RecurringBookingSkip
from test_admin_booking_service import admin_case, _seed_owned, _rule  # noqa: F401


@pytest.mark.asyncio
async def test_admin_cancel_preserves_regular_rule_records_skip_and_notifies_client(admin_case):
    case = admin_case
    event = _seed_owned(case, "source")
    rule, day = _rule(case, owner=101)
    event["extendedProperties"]["private"].update(booking_origin="recurring", recurring_subscription_id=str(rule))
    source = deepcopy(event)
    result = await case.scheduler.admin_cancel_appointment(909, 101, case.snapshot, source)
    assert result["cancelled"]
    assert not case.s.calendar.events["source"].get("extendedProperties", {}).get("private", {}).get("telegram_chat_id")
    with case.s.db.get_session() as session:
        assert session.get(RecurringBooking, rule)
        assert session.get(RecurringBookingSkip, (rule, day.isoformat()))
        notice = session.get(NotificationOutbox, result["client_notification_key"])
        assert notice.recipient_id == 101 and notice.status == "pending"
        assert "отменена терапевтом" in notice.text
    assert appointment_history.recent(case.s.db, 101)[0]["action"] == "cancelled"
    before = len(case.s.calendar.writes)
    with pytest.raises(AdminBookingRejected):
        await case.scheduler.admin_cancel_appointment(909, 101, case.snapshot, source)
    assert len(case.s.calendar.writes) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("overlap_owner", [None, 202])
async def test_admin_transfer_keeps_owner_and_delivery_is_not_acknowledged_for_client(admin_case, overlap_owner):
    case = admin_case
    source = deepcopy(_seed_owned(case, "source"))
    slot = case.s.calendar.slot(case.s.calendar.add_slot("target", days=3))
    neighbor = (deepcopy(_seed_owned(case, "neighbor", days=3, owner=overlap_owner))
                if overlap_owner is not None else None)
    result = await case.scheduler.admin_reschedule_appointment(909, 101, case.snapshot, source, slot)
    assert result["status"] == "success"
    assert case.s.calendar.events["target"]["extendedProperties"]["private"]["telegram_chat_id"] == "101"
    assert not case.s.calendar.events["source"]["extendedProperties"]["private"].get("telegram_chat_id")
    with case.s.db.get_session() as session:
        notice = session.get(NotificationOutbox, result["client_notification_key"])
        assert notice.recipient_id == 101 and notice.status == "pending"
    assert appointment_history.recent(case.s.db, 101)[0]["action"] == "rescheduled"
    if neighbor is not None:
        assert case.s.calendar.events["neighbor"] == neighbor


@pytest.mark.asyncio
async def test_admin_transfer_still_rejects_duplicate_meeting_for_same_client(admin_case):
    from appointment_bot.rescheduling import RescheduleRejected

    case = admin_case
    source = deepcopy(_seed_owned(case, "source"))
    slot = case.s.calendar.slot(case.s.calendar.add_slot("target", days=3))
    _seed_owned(case, "neighbor", days=3)
    before = deepcopy(case.s.calendar.events)
    with pytest.raises(RescheduleRejected, match="у вас уже есть другая запись"):
        await case.scheduler.admin_reschedule_appointment(909, 101, case.snapshot, source, slot)
    assert case.s.calendar.events == before
    assert not case.s.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "reschedule"])
@pytest.mark.parametrize("change", ["actor", "blocked", "profile", "foreign", "past", "cancellation", "replacement"])
async def test_card_backend_denies_invalid_authority_without_calendar_write(admin_case, action, change):
    case = admin_case
    source = deepcopy(_seed_owned(case, "source", owner=202 if change == "foreign" else 101,
                                  days=-1 if change == "past" else 2))
    slot = case.s.calendar.slot(case.s.calendar.add_slot("target", days=3))
    if change in {"blocked", "profile", "cancellation", "replacement"}:
        with case.s.db.get_session() as session:
            if change == "blocked":
                session.add(BlockedUser(chat_id=101, blocked_by=909))
            elif change in {"cancellation", "replacement"}:
                session.add(PendingRecurringOperation(chat_id=101, kind=change, payload="{}"))
            else:
                session.get(Client, 101).name = "Changed"
            session.commit()
    method = getattr(case.scheduler, f"admin_{action}_appointment")
    with pytest.raises(AdminBookingRejected):
        await method(101 if change == "actor" else 909, 101, case.snapshot, source,
                     *([slot] if action == "reschedule" else []))
    assert not case.s.calendar.writes


@pytest.mark.asyncio
async def test_admin_transfer_cannot_take_foreign_regular_reservation(admin_case):
    case = admin_case
    source = deepcopy(_seed_owned(case, "source"))
    slot = case.s.calendar.slot(case.s.calendar.add_slot("target", days=3))
    _rule(case, days=3)
    with pytest.raises(AdminBookingRejected):
        await case.scheduler.admin_reschedule_appointment(909, 101, case.snapshot, source, slot)
    assert not case.s.calendar.writes
