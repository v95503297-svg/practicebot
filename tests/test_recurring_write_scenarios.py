"""Fresh time checks immediately before transfer PUT, after OAuth yields."""

import datetime as dt
from copy import deepcopy

import pytest

from appointment_bot import google_calendar_client, rescheduling
from appointment_bot.database_models import PendingReschedule
from test_booking_lead_time import frozen_module


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["claim", "release", "rollback"])
async def test_transfer_checks_time_after_oauth_without_losing_original(booking_scenario, monkeypatch, phase):
    case = booking_scenario
    source = case.calendar.add_slot("source", days=2)
    case.calendar.events["source"].update(summary="Клиент записан (Synthetic)",
        extendedProperties={"private": {"telegram_chat_id": "101", "booking_origin": "manual"}})
    source = deepcopy(case.calendar.events["source"])
    target = case.calendar.add_slot("target", days=3)
    source_start = dt.datetime.fromisoformat(source["start"]["dateTime"])
    target_start = dt.datetime.fromisoformat(target["start"]["dateTime"])
    expected_source = deepcopy(source)
    if phase == "claim":
        # Keep the source in the future, with the new slot near the 14h boundary.
        target_start = source_start - dt.timedelta(hours=1)
        target["start"] = {"dateTime": target_start.isoformat()}
        target["end"] = {"dateTime": (target_start + dt.timedelta(hours=1)).isoformat()}
        case.calendar.events["target"] = deepcopy(target)
        before = target_start - dt.timedelta(hours=14, seconds=1)
        after = target_start - dt.timedelta(hours=14) + dt.timedelta(seconds=1)
        token_number = 6  # Three start reads, two resume reads, then claim PUT.
    else:
        before, after = source_start - dt.timedelta(seconds=1), source_start
        token_number = 9  # Initial reads, claim/read-back, fresh source, release PUT.
        if phase == "rollback":
            expected_source["description"] = "Externally edited during transfer"

            async def change_source(event_id, body):
                if event_id == "target":
                    case.calendar.events["source"]["description"] = expected_source["description"]

            case.calendar.before_write = change_source
    monkeypatch.setattr(rescheduling, "dt", frozen_module(before))
    tokens = 0

    async def token():
        nonlocal tokens
        tokens += 1
        if tokens == token_number:
            monkeypatch.setattr(rescheduling, "dt", frozen_module(after))
        return "scenario-test-token"

    monkeypatch.setattr(google_calendar_client, "get_valid_token", token)
    service = rescheduling.RescheduleService(case.db)
    result = await service.start(101, source, case.calendar.slot(target))
    assert tokens == token_number
    assert case.calendar.events["source"] == expected_source
    if phase == "claim":
        assert result.status == "unchanged" and not case.calendar.writes
        assert service.pending(101) is None
    else:
        assert result.status == "review"
        assert [identity for identity, body in case.calendar.writes] == ["target"]
        assert service.pending(101)["phase"] == "review"
        # Recovery must retain both for review rather than removing a started source.
        result = await rescheduling.RescheduleService(case.db).resume(101)
        assert result.status == "review" and len(case.calendar.writes) == 1
        with case.db.get_session() as session:
            assert session.get(PendingReschedule, 101) is not None
