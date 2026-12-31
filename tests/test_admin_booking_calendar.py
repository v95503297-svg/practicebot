"""Offline calendar reads for therapist-created future appointments."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import config, google_calendar_services as calendar


def _clock(now):
    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    return SimpleNamespace(datetime=FrozenDateTime, date=dt.date, time=dt.time,
                           timedelta=dt.timedelta, timezone=dt.timezone)


def _event(event_id, start, *, utc=False):
    zone = dt.timezone.utc if utc else config.DEFAULT_TIMEZONE
    return {
        "id": event_id, "etag": '"synthetic-version"', "summary": config.settings.FREE_SLOT_SUMMARY,
        "start": {"dateTime": start.astimezone(zone).isoformat()},
        "end": {"dateTime": (start + dt.timedelta(hours=1)).astimezone(zone).isoformat()},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("utc", [False, True], ids=["moscow", "utc"])
async def test_admin_zero_lead_accepts_only_strictly_future_slots_and_keeps_client_default(monkeypatch, utc):
    now = dt.datetime.fromisoformat("2030-01-01T23:59:59+03:00")
    monkeypatch.setattr(calendar, "datetime", _clock(now))
    events = [
        _event(str(seconds), now + dt.timedelta(seconds=seconds), utc=utc)
        for seconds in (-1, 0, 1, 14 * 3600 - 1, 14 * 3600)
    ]
    listing = AsyncMock(return_value=events)
    monkeypatch.setattr(calendar, "_list_events", listing)

    admin = await calendar.get_free_slots_for_date_range(
        now.date(), now.date() + dt.timedelta(days=1), minimum_lead_time_hours=0,
    )
    assert [slot["event_id"] for slots in admin.values() for slot in slots] == ["1", "50399", "50400"]
    assert set(admin) == {"2030-01-02"}
    # The override is per call; a later regular client request retains 14 hours.
    assert config.BOOKING_LEAD_TIME_HOURS == 14
    client = await calendar.get_free_slots_for_date_range(now.date(), now.date() + dt.timedelta(days=1))
    assert [slot["event_id"] for slots in client.values() for slot in slots] == ["50400"]
    single_day = await calendar.get_free_slots("2030-01-02")
    assert [slot["event_id"] for slot in single_day] == ["50400"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lead", [-1, 15, float("nan"), float("inf"), "0", None])
async def test_invalid_lead_override_is_rejected_before_calendar_read(monkeypatch, lead):
    listing = AsyncMock()
    monkeypatch.setattr(calendar, "_list_events", listing)
    with pytest.raises(ValueError):
        await calendar.get_free_slots_for_date_range(dt.date(2030, 1, 1), dt.date(2030, 1, 2),
                                                     minimum_lead_time_hours=lead)
    listing.assert_not_awaited()


@pytest.mark.asyncio
async def test_booking_context_includes_all_event_kinds_with_bounded_private_projection(monkeypatch):
    first, last = dt.date(2030, 1, 1), dt.date(2030, 2, 3)
    events = [
        {"id": "free", "summary": config.settings.FREE_SLOT_SUMMARY},
        {"id": "alter", "summary": "Alter: Synthetic client"},
        {"id": "owned", "extendedProperties": {"private": {"telegram_chat_id": "123"}}},
        {"id": "all-day", "start": {"date": "2030-01-02"}, "end": {"date": "2030-01-03"}},
        {"id": "transparent", "transparency": "transparent"},
    ]
    listing = AsyncMock(return_value=events)
    monkeypatch.setattr(calendar, "_list_events", listing)
    assert await calendar.get_booking_calendar_events(first, last) == events
    listing.assert_awaited_once()
    params = listing.await_args.args[0]
    assert params["timeMin"] == "2030-01-01T00:00:00+03:00"
    assert params["timeMax"] == "2030-02-04T00:00:00+03:00"
    assert params["singleEvents"] is True
    assert params["orderBy"] == "startTime"
    assert "q" not in params and "privateExtendedProperty" not in params
    assert params["fields"] == (
        "nextPageToken,items(id,etag,summary,status,start,end,colorId,extendedProperties,transparency)"
    )
    assert "description" not in params["fields"] and "attendees" not in params["fields"]


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [dt.date(2029, 12, 31), dt.date(2030, 2, 4)])
async def test_booking_context_rejects_reversed_or_unbounded_range_before_read(monkeypatch, end):
    listing = AsyncMock()
    monkeypatch.setattr(calendar, "_list_events", listing)
    with pytest.raises(ValueError):
        await calendar.get_booking_calendar_events(dt.date(2030, 1, 1), end)
    listing.assert_not_awaited()
