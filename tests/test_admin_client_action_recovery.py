"""On-behalf authorization survives interruption/restart without sacrificing an already claimed slot."""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from appointment_bot import google_calendar_services as calendar
from appointment_bot.admin_booking import AdminBookingRejected
from appointment_bot.config import settings
from appointment_bot.database_models import BlockedUser, Client, NotificationOutbox
from appointment_bot.rescheduling import RescheduleRejected, RescheduleService
from test_admin_booking_service import admin_case, _seed_owned  # noqa: F401


async def interrupted_transfer(case, monkeypatch, *, claimed=False):
    source = deepcopy(_seed_owned(case, "source"))
    target = case.s.calendar.add_slot("target", days=3)
    slot = case.s.calendar.slot(target)
    if claimed:
        case.s.calendar.interrupt_after_write_id = "target"
        with pytest.raises(asyncio.CancelledError):
            await case.scheduler.admin_reschedule_appointment(909, 101, case.snapshot, source, slot)
    else:
        with monkeypatch.context() as scoped:
            scoped.setattr(case.scheduler.rescheduling, "resume", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await case.scheduler.admin_reschedule_appointment(909, 101, case.snapshot, source, slot)
    # A new service instance has no knowledge of the previous admin callback.
    recovered = RescheduleService(case.s.db, notifications=case.notifications)
    journal = recovered.pending(101)
    assert journal["phase"] == "claim"
    assert journal["admin_actor"] == 909 and journal["admin_client"] == case.snapshot
    assert case.s.calendar.events["source"] == source
    assert [event_id for event_id, _ in case.s.calendar.writes] == (["target"] if claimed else [])
    return recovered, source, target


def change_authority(case, monkeypatch, change):
    if change == "revoked":
        monkeypatch.setattr(settings, "ADMIN_IDS", [1001])
    elif change != "unchanged":
        with case.s.db.get_session() as session:
            if change == "profile":
                session.get(Client, 101).telegram_contact = "@changed_synthetic_contact"
            else:
                session.add(BlockedUser(chat_id=101, blocked_by=909))
            session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoked", "profile", "blocked", "unchanged"])
@pytest.mark.parametrize("claimed", [False, True])
async def test_recovery_rechecks_persisted_admin_authority_only_before_a_new_claim(admin_case, monkeypatch, change, claimed):
    case = admin_case
    recovered, source, target = await interrupted_transfer(case, monkeypatch, claimed=claimed)
    change_authority(case, monkeypatch, change)
    result = await recovered.resume(101)
    success = claimed or change == "unchanged"
    assert result.status == ("success" if success else "unchanged")
    assert recovered.pending(101) is None
    if success:
        assert [event_id for event_id, _ in case.s.calendar.writes] == ["target", "source"]
        assert case.s.calendar.events["target"]["extendedProperties"]["private"]["telegram_chat_id"] == "101"
        assert not case.s.calendar.events["source"].get("extendedProperties", {}).get("private", {}).get("telegram_chat_id")
    else:
        assert case.s.calendar.events["source"] == source
        assert case.s.calendar.events["target"] == target
        assert not case.s.calendar.writes
    with case.s.db.get_session() as session:
        notice = session.get(NotificationOutbox, result.notification_key + ":client")
        assert notice.recipient_id == 101 and notice.subject_id == 101 and notice.status == "pending"
    # Replaying recovery cannot perform a second claim/release or acknowledge delivery.
    writes = deepcopy(case.s.calendar.writes)
    assert await recovered.resume(101) is None
    assert case.s.calendar.writes == writes
    case.s.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoked", "profile"])
async def test_authority_changed_during_recovery_calendar_read_is_checked_before_put(admin_case, monkeypatch, change):
    case = admin_case
    recovered, source, target = await interrupted_transfer(case, monkeypatch)
    original = calendar.get_event

    async def change_after_read(event_id):
        event = await original(event_id)
        if event_id == "target":
            change_authority(case, monkeypatch, change)
        return event

    monkeypatch.setattr(calendar, "get_event", change_after_read)
    result = await recovered.resume(101)
    assert result.status == "unchanged"
    assert case.s.calendar.events["source"] == source
    assert case.s.calendar.events["target"] == target
    assert not case.s.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "reschedule"])
@pytest.mark.parametrize("expected", [None, {}, {"chat_id": 101}, [], {"chat_id": 202, "name": "Other", "telegram_contact": None, "reminder_hours": None}])
async def test_missing_or_wrong_client_snapshot_cannot_authorize_an_action(admin_case, action, expected):
    case = admin_case
    source = deepcopy(_seed_owned(case, "source"))
    slot = case.s.calendar.slot(case.s.calendar.add_slot("target", days=3))
    method = getattr(case.scheduler, f"admin_{action}_appointment")
    with pytest.raises(AdminBookingRejected):
        await method(909, 101, expected, source, *([slot] if action == "reschedule" else []))
    assert not case.s.calendar.requests
    assert not case.s.calendar.writes
    assert case.scheduler.rescheduling.pending(101) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "reschedule"])
async def test_forged_bot_title_does_not_authorize_a_live_alter_event_even_with_matching_owner_and_etag(admin_case, action):
    case = admin_case
    live = _seed_owned(case, "source")
    spoofed = deepcopy(live)
    live["summary"] = "📔 Alter: Synthetic Client"
    before = deepcopy(live)
    slot = case.s.calendar.slot(case.s.calendar.add_slot("target", days=3))
    method = getattr(case.scheduler, f"admin_{action}_appointment")
    with pytest.raises((AdminBookingRejected, RescheduleRejected, calendar.CalendarConflictError)):
        await method(909, 101, case.snapshot, spoofed, *([slot] if action == "reschedule" else []))
    assert case.s.calendar.events["source"] == before
    assert not case.s.calendar.writes
    assert case.scheduler.rescheduling.pending(101) is None
