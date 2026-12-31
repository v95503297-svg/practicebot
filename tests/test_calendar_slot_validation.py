"""Bad or owned calendar records must never become bookable free choices."""

import datetime as dt
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from appointment_bot import google_calendar_services as calendar
from test_booking_lead_time import event, frozen_module

NOW = dt.datetime.fromisoformat("2030-01-01T00:00:00+03:00")


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", [
    {"summary": None}, {"start": {"dateTime": "not-a-date"}}, {"end": {}},
    {"end": {"dateTime": "2030-01-01T12:00:00+03:00"}}, {"id": None}, {"etag": None},
    {"extendedProperties": {"private": {"telegram_chat_id": "101"}}},
    {"start": {"dateTime": "9999-12-31T23:00:00Z"}, "end": {"dateTime": "9999-12-31T23:30:00Z"}},
    {"start": {"dateTime": "0001-01-01T00:00:00+23:00"}, "end": {"dateTime": "0001-01-01T01:00:00+23:00"}},
    {"start": {"date": "2030-01-02", "dateTime": "2030-01-02T00:00:00+03:00"}},
])
async def test_invalid_or_owned_free_event_does_not_break_or_pollute_choices(monkeypatch, mutation):
    monkeypatch.setattr(calendar, "datetime", frozen_module(NOW))
    good = event("good", NOW + dt.timedelta(days=1))
    bad = {**deepcopy(good), "id": "bad", **mutation}
    listing = AsyncMock(return_value=[bad, good])
    monkeypatch.setattr(calendar, "_list_events", listing)
    result = await calendar.get_free_slots("2030-01-02")
    assert [slot["event_id"] for slot in result] == ["good"]
    assert "extendedProperties" in listing.await_args.args[0]["fields"]
    assert "101" not in str(result)


@pytest.mark.asyncio
async def test_slots_outside_requested_local_dates_are_excluded(monkeypatch):
    monkeypatch.setattr(calendar, "datetime", frozen_module(NOW))
    monkeypatch.setattr(calendar, "_list_events", AsyncMock(return_value=[
        event("before", NOW + dt.timedelta(hours=23)),
        event("inside", NOW + dt.timedelta(days=1, hours=12)),
        event("after", NOW + dt.timedelta(days=2)),
    ]))
    found = await calendar.get_free_slots_for_date_range(dt.date(2030, 1, 2), dt.date(2030, 1, 2))
    assert set(found) == {"2030-01-02"}
    assert [slot["event_id"] for slot in found["2030-01-02"]] == ["inside"]


@pytest.mark.asyncio
async def test_recommendations_are_computed_once_for_a_multiday_read(monkeypatch, mocker):
    monkeypatch.setattr(calendar, "datetime", frozen_module(NOW))
    events = []
    for day in range(1, 31):
        start = NOW + dt.timedelta(days=day, hours=10)
        events.extend([
            event(f"free-{day}", start),
            {**event(f"alter-{day}", start + dt.timedelta(hours=1)), "summary": "Alter: Synthetic neighbor"},
        ])
    monkeypatch.setattr(calendar, "_list_events", AsyncMock(return_value=events))
    rank = mocker.spy(calendar, "recommend_nearby_slots")
    found = await calendar.get_free_slots_for_date_range(
        dt.date(2030, 1, 2), dt.date(2030, 1, 31), include_recommendations=True,
    )
    assert len(found) == 30
    assert all(slot["recommended"] for slots in found.values() for slot in slots)
    assert rank.call_count == 1


@pytest.mark.parametrize("recommendations", [False, True])
def test_slot_grouping_reuses_validated_local_dates(mocker, recommendations):
    events = [event("one", NOW + dt.timedelta(days=1, hours=22)),
              event("two", NOW + dt.timedelta(days=2, hours=10))]
    # UTC date differs from Moscow: grouping must use the parsed local day.
    events[1]["start"]["dateTime"] = "2030-01-02T22:00:00Z"
    events[1]["end"]["dateTime"] = "2030-01-02T23:00:00Z"
    before = deepcopy(events)
    parse = mocker.spy(calendar, "event_interval")
    found = calendar.free_slots_from_events(events, dt.date(2030, 1, 2), dt.date(2030, 1, 3),
                                             now=NOW, include_recommendations=recommendations)
    assert {day: [slot["event_id"] for slot in slots] for day, slots in found.items()} == {
        "2030-01-02": ["one"], "2030-01-03": ["two"],
    }
    assert parse.call_count == len(events)  # No second parse just to group the slots.
    assert events == before
    assert all("_day" not in slot for slots in found.values() for slot in slots)
