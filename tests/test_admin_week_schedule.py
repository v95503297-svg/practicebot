"""Weekly workload is bounded, read-only and based on interval unions."""

import asyncio
import datetime as dt
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from appointment_bot import therapist_schedule as schedule, google_calendar_client as transport

MONDAY = dt.date(2030, 1, 7)


def event(identity, hour=9, duration=1, *, day=0, source="bot", **extra):
    start = schedule.midnight(MONDAY + dt.timedelta(days=day)) + dt.timedelta(hours=hour)
    return {"id": identity, "summary": f"Клиент записан ({identity})" if source == "bot" else f"📹 Alter: {identity}",
            "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start + dt.timedelta(hours=duration)).isoformat()},
            **extra}


def test_overlapping_nested_adjacent_events_are_not_double_counted_as_work_or_gaps():
    events = [event("one", 9, 2), event("two", 10, 2, source="alter"), event("nested", 10.5, 0.5),
              event("later", 13, 1), event("adjacent", 14, 1)]
    events += [events[0], event("free", summary="Свободно"), event("personal", summary="Обед"),
               event("cancelled", status="cancelled"), event("outside", day=7)]
    before = deepcopy(events)
    result = schedule.summarize_week(list(reversed(events)), MONDAY)

    assert result.count == 5 and (result.bot_count, result.alter_count) == (4, 1)
    assert result.busy_seconds == 5 * 3600 and result.gap_seconds == 3600
    monday = result.days[0]
    assert monday.starts == 5 and monday.continuations == 0 and monday.overlapping
    assert len(monday.busy) == 2 and len(monday.gaps) == 1
    assert [(start.hour, end.hour) for start, end in monday.gaps] == [(12, 13)]
    assert [item.event_id for item in monday.appointments] == ["one", "two", "nested", "later", "adjacent"]
    assert len(result.days) == 7 and all(not day.appointments for day in result.days[1:])
    assert events == before


def test_cross_midnight_and_week_boundaries_clip_work_but_count_each_meeting_once():
    result = schedule.summarize_week([
        event("from-previous-week", day=-1, hour=23, duration=2),
        event("overnight", hour=23, duration=2),
        event("to-next-week", day=6, hour=23, duration=2),
        event("ends-at-boundary", day=-1, hour=23), event("starts-at-end", day=7, hour=0),
    ], MONDAY)

    assert result.count == 3 and result.busy_seconds == 4 * 3600
    assert (result.days[0].starts, result.days[0].continuations) == (1, 1)
    assert (result.days[1].starts, result.days[1].continuations) == (0, 1)
    assert result.days[0].busy_seconds == 7200
    assert result.days[0].gap_seconds == 22 * 3600
    assert result.days[1].gap_seconds == result.days[6].gap_seconds == 0


def test_empty_week_has_no_gaps_or_work_and_normalizes_any_weekday():
    result = schedule.summarize_week([], MONDAY + dt.timedelta(days=6))
    assert result.start == MONDAY and result.count == result.busy_seconds == result.gap_seconds == 0
    assert [day.date for day in result.days] == [MONDAY + dt.timedelta(days=index) for index in range(7)]


def test_bad_client_events_report_incomplete_data_without_exposing_descriptions():
    result = schedule.summarize_week([
        event("all-day", start={"date": MONDAY.isoformat()}, end={"date": (MONDAY + dt.timedelta(days=1)).isoformat()}),
        event("bad", start=None), event("missing", id=None), event("reverse", duration=-1),
        event("overflow", start={"dateTime": "9999-12-31T23:00:00Z"}, end={"dateTime": "9999-12-31T23:30:00Z"}),
        event("mixed", start={"date": MONDAY.isoformat(), "dateTime": "2030-01-07T09:00:00+03:00"}),
        event("good", description="Not part of weekly presentation"), None, "bad", {"summary": None},
    ], MONDAY)
    assert result.skipped == 6 and result.count == 1
    assert "Not part" not in repr(result)


def test_timezone_and_naive_values_use_local_days_and_names_are_plain_single_line_text():
    result = schedule.summarize_week([
        event("utc", summary="📹 Alter: A\nB\x00", start={"dateTime": "2030-01-06T22:00:00Z"},
              end={"dateTime": "2030-01-06T23:00:00Z"}),
        event("naive", summary="Клиент записан (<b>Имя</b>)", start={"dateTime": "2030-01-07T03:00:00"},
              end={"dateTime": "2030-01-07T04:00:00"}),
    ], MONDAY)
    assert [item.start.hour for item in result.days[0].appointments] == [1, 3]
    assert [item.name for item in result.days[0].appointments] == ["A B", "<b>Имя</b>"]


@pytest.mark.parametrize("invalid", [None, "2030-01-07", dt.datetime(2030, 1, 7), dt.date.max])
def test_bad_week_requests_are_rejected(invalid):
    with pytest.raises(ValueError):
        schedule.monday_for(invalid)


@pytest.mark.asyncio
async def test_load_week_reads_one_exact_week_and_only_minimal_calendar_fields(monkeypatch):
    listing = AsyncMock(return_value=[event("example")])
    monkeypatch.setattr(schedule, "list_events", listing)
    build_day = Mock(wraps=schedule._day_schedule)
    monkeypatch.setattr(schedule, "_day_schedule", build_day)
    result = await schedule.load_week(MONDAY + dt.timedelta(days=3))
    assert result.count == 1
    listing.assert_awaited_once()
    params = listing.await_args.args[0]
    assert params["timeMin"] == "2030-01-07T00:00:00+03:00"
    assert params["timeMax"] == "2030-01-14T00:00:00+03:00"
    assert params["fields"] == "nextPageToken,items(id,summary,status,start,end)"
    assert params["singleEvents"] is True and params["showDeleted"] is False
    assert "privateExtendedProperty" not in params and "q" not in params
    assert build_day.call_count == 7


@pytest.mark.asyncio
async def test_day_builds_only_one_slice_with_same_boundaries_duplicates_and_marks_as_week(monkeypatch):
    from appointment_bot import attendance

    events = [
        event("from-previous-week", day=-1, hour=23, duration=2),
        event("overnight", hour=23, duration=2),
        event("overlap", day=2, hour=9, duration=3), event("nested", day=2, hour=10, duration=1),
        event("after-gap", day=2, hour=13, source="alter"),
        event("to-next-week", day=6, hour=23, duration=2),
        event("ends-at-start", day=-1, hour=23), event("starts-at-end", day=7, hour=0),
        event("duplicate", day=1), event("duplicate", day=2),
        event("bad", end={}), event("missing", id=None),
        event("cancelled", status="cancelled"), event("free", summary="Свободно"),
    ]
    original = deepcopy(events)
    marks = frozenset({"overnight", "from-previous-week"})
    expected = schedule.summarize_week(events, MONDAY, no_show_ids=marks)
    assert expected.days[0].continuations == 1 and expected.days[1].continuations == 1
    assert expected.days[2].overlapping and expected.days[2].gap_seconds == 3600
    assert "duplicate" not in {item.event_id for item in expected.days[2].appointments}
    listing, lookup = AsyncMock(return_value=events), Mock(return_value=marks)
    build_day = Mock(wraps=schedule._day_schedule)
    monkeypatch.setattr(schedule, "list_events", listing)
    monkeypatch.setattr(attendance, "marked_occurrences", lookup)
    monkeypatch.setattr(schedule, "_day_schedule", build_day)
    db, now = object(), schedule.midnight(MONDAY + dt.timedelta(days=8))

    for offset in range(7):
        day = MONDAY + dt.timedelta(days=offset)
        daily = await schedule.load_day(day, db=db, now=now)
        assert daily == expected.days[offset]
        assert daily.skipped == 2
        assert build_day.call_count == offset + 1
        assert listing.await_count == lookup.call_count == offset + 1
        params = listing.await_args.args[0]
        assert params["timeMin"] == schedule.midnight(day).isoformat()
        assert params["timeMax"] == schedule.midnight(day + dt.timedelta(days=1)).isoformat()
        assert "extendedProperties" in params["fields"]
        lookup.assert_called_with(db, events, now=now)
    assert events == original


@pytest.mark.asyncio
async def test_day_reopening_reads_fresh_events_and_marks_including_empty_result(monkeypatch):
    from appointment_bot import attendance

    original, moved = event("session", hour=9), event("session", hour=10)
    listing = AsyncMock(side_effect=[[original], [moved], []])
    lookup = Mock(side_effect=[frozenset({"session"}), frozenset(), frozenset()])
    build_day = Mock(wraps=schedule._day_schedule)
    monkeypatch.setattr(schedule, "list_events", listing)
    monkeypatch.setattr(attendance, "marked_occurrences", lookup)
    monkeypatch.setattr(schedule, "_day_schedule", build_day)
    db, now = object(), schedule.midnight(MONDAY + dt.timedelta(days=1))
    first = await schedule.load_day(MONDAY, db=db, now=now)
    second = await schedule.load_day(MONDAY, db=db, now=now)
    empty = await schedule.load_day(MONDAY, db=db, now=now)
    assert first.appointments[0].start.hour == 9 and first.appointments[0].no_show
    assert second.appointments[0].start.hour == 10 and not second.appointments[0].no_show
    assert not empty.appointments and not empty.busy and empty.busy_seconds == empty.gap_seconds == 0
    assert listing.await_count == lookup.call_count == build_day.call_count == 3


@pytest.mark.asyncio
async def test_invalid_day_fails_before_calendar_or_attendance_reads(monkeypatch):
    from appointment_bot import attendance

    listing, lookup = AsyncMock(), Mock()
    monkeypatch.setattr(schedule, "list_events", listing)
    monkeypatch.setattr(attendance, "marked_occurrences", lookup)
    for invalid in (None, "2030-01-07", dt.datetime(2030, 1, 7), dt.date.max):
        with pytest.raises(ValueError):
            await schedule.load_day(invalid, db=object())
    listing.assert_not_awaited()
    lookup.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", ["calendar", "attendance"])
async def test_day_read_errors_do_not_become_empty_schedules(monkeypatch, failed):
    from appointment_bot import attendance

    error = transport.CalendarUnavailableError("Synthetic") if failed == "calendar" else attendance.AttendanceError("Synthetic")
    listing = AsyncMock(side_effect=error) if failed == "calendar" else AsyncMock(return_value=[event("session")])
    lookup = Mock(side_effect=error) if failed == "attendance" else Mock()
    monkeypatch.setattr(schedule, "list_events", listing)
    monkeypatch.setattr(attendance, "marked_occurrences", lookup)
    with pytest.raises(type(error)):
        await schedule.load_day(MONDAY, db=object())
    if failed == "calendar":
        lookup.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["day", "week"])
async def test_weekly_fetch_includes_later_gateway_pages(monkeypatch, period):
    request = httpx.Request("GET", "https://example.invalid/events")
    client = SimpleNamespace(get=AsyncMock(side_effect=[
        httpx.Response(200, request=request, json={"items": [event("first")], "nextPageToken": "page-2"}),
        httpx.Response(200, request=request, json={"items": [event("second", hour=11, source="alter")]}),
    ]))
    monkeypatch.setattr(transport, "get_valid_token", AsyncMock(return_value="test-only"))
    monkeypatch.setattr(transport, "get_http_client", lambda: client)
    monkeypatch.setattr(schedule, "CALENDAR_MAX_PAGES", 2)
    result = await (schedule.load_week(MONDAY) if period == "week" else schedule.load_day(MONDAY))
    if period == "week":
        assert result.count == 2 and result.alter_count == 1
    else:
        assert len(result.appointments) == 2 and result.appointments[1].source == "alter"
    assert client.get.await_count == 2
    assert client.get.await_args.kwargs["params"]["pageToken"] == "page-2"


@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["day", "week"])
@pytest.mark.parametrize("failure", ["timeout", "page_limit"])
async def test_schedule_rejects_partial_pages_before_attendance_and_summary(mocker, period, failure):
    from appointment_bot import attendance

    request = httpx.Request("GET", "https://example.invalid/events")
    cancelled = asyncio.Event()

    async def fetch_page(*args, **kwargs):
        if "pageToken" in kwargs["params"] and failure == "timeout":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return httpx.Response(200, request=request, json={
            "items": [event("partial")],
            "nextPageToken": "page-3" if "pageToken" in kwargs["params"] else "page-2",
        })

    client = SimpleNamespace(get=AsyncMock(side_effect=fetch_page))
    mocker.patch.object(transport, "get_valid_token", new=AsyncMock(return_value="test-only"))
    mocker.patch.object(transport, "get_http_client", return_value=client)
    mocker.patch.object(schedule, "CALENDAR_TIMEOUT_SECONDS", 0.02)
    mocker.patch.object(schedule, "CALENDAR_MAX_PAGES", 2)
    marks = mocker.patch.object(attendance, "marked_occurrences")
    summarize = mocker.spy(schedule, "_week_appointments")
    with pytest.raises(transport.CalendarServiceError):
        await (schedule.load_week(MONDAY, db=Mock()) if period == "week"
               else schedule.load_day(MONDAY, db=Mock()))
    assert client.get.await_count == 2
    assert cancelled.is_set() == (failure == "timeout")
    marks.assert_not_called()
    summarize.assert_not_called()
