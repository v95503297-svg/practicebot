"""Private complete client history, calendar-month periods and inclusive Moscow dates."""

import asyncio
import traceback
from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from appointment_bot import attendance, client_statistics as stats
from appointment_bot import google_calendar_client as transport
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import Base, Client
from appointment_bot.repositories import DatabaseOperationError
from scenario_support import _block_network

USER = 2001
NOW = datetime(2032, 3, 31, 12, tzinfo=timezone(timedelta(hours=3)))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    denied = _block_network(monkeypatch)
    monkeypatch.setattr(transport, "initialize_credentials", denied)
    monkeypatch.setattr(transport, "initialize_http_client", denied)


@pytest.fixture
def db():
    database = Database("sqlite:///:memory:")
    Base.metadata.create_all(database.engine)
    with database.get_session() as session:
        session.add(Client(chat_id=USER, name="SYNTHETIC_PRIVATE_NAME"))
        session.commit()
    yield database
    database.engine.dispose()


def event(event_id="session", *, start=None, end=None, owner=USER, **extra):
    start = start or NOW - timedelta(hours=3)
    end = end or start + timedelta(hours=1)
    return {"id": event_id, "status": "confirmed", "summary": "Клиент записан (SYNTHETIC_PRIVATE_NAME)",
            "start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()},
            "extendedProperties": {"private": {"telegram_chat_id": str(owner)}}, **extra}


async def history(mocker, db, events, now=NOW):
    mocker.patch.object(stats, "list_events", new=AsyncMock(return_value=events))
    return await stats.load_history(db, USER, now)


@pytest.mark.asyncio
async def test_all_time_reaches_first_surviving_appointment_over_five_years_ago(db, mocker):
    oldest = event("oldest", start=NOW.replace(year=2010, month=1, day=10),
                   created="2032-01-01T00:00:00Z", description="PRIVATE_NOTES", attendees=["PRIVATE_EMAIL"])
    records = [event("recent"), oldest]
    original = deepcopy(records)
    result = await history(mocker, db, records)
    fetch = stats.list_events
    fetch.assert_awaited_once()
    params = fetch.await_args.args[0]
    assert "timeMin" not in params
    assert params["timeMax"] == result.as_of.isoformat()
    assert params["privateExtendedProperty"] == f"telegram_chat_id={USER}"
    assert params["singleEvents"] is True and params["showDeleted"] is False
    assert params["fields"] == "nextPageToken,items(id,summary,status,start,end,extendedProperties(private(telegram_chat_id)))"
    assert fetch.await_args.kwargs["max_pages"] == stats.HISTORY_MAX_PAGES
    assert fetch.await_args.kwargs["require_full_access"] is True
    assert result.chat_id == USER and result.first_date == date(2010, 1, 10)
    assert result.as_of.tzinfo.zone == "Europe/Moscow"
    assert stats.preset_range(result, None) == (date(2010, 1, 10), NOW.date())
    assert stats.summarize(result, *stats.preset_range(result, None)).past_count == 2
    assert all(value not in repr(asdict(result)) for value in
               ("SYNTHETIC_PRIVATE_NAME", "PRIVATE_NOTES", "PRIVATE_EMAIL", "oldest", "summary"))
    assert records == original
    with pytest.raises(FrozenInstanceError):
        result.chat_id = USER + 1
    with pytest.raises(FrozenInstanceError):
        result.items[0].no_show = True


@pytest.mark.asyncio
async def test_completed_own_bot_events_only_with_end_now_included(db, mocker):
    records = [event("ends-now", end=NOW), event("foreign", owner=USER + 1),
               event("alter", summary="Alter: SYNTHETIC_PRIVATE_NAME"),
               event("cancelled", status="cancelled"), event("personal", summary="Личная встреча"),
               event("ongoing", start=NOW - timedelta(minutes=10)), event("future", start=NOW),
               event("missing-owner", extendedProperties={})]
    result = await history(mocker, db, records)
    assert len(result.items) == 1 and result.items[0].end == NOW and result.skipped == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, 2.001, "2001.0", "+2001", " 2001", "۲۰۰۱", None, [], {}, 2**63])
async def test_ownership_requires_explicit_valid_id_and_never_name(db, mocker, owner):
    record = event(extendedProperties={"private": {"telegram_chat_id": owner}})
    result = await history(mocker, db, [record])
    assert result.items == () and result.first_date is None and result.skipped == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"start": None}, {"start": {"date": "2032-03-01"}}, {"end": {}},
    {"start": {"dateTime": "2032-03-01T09:00:00"}}, {"start": {"dateTime": "PRIVATE_BROKEN_DATE"}},
    {"start": {"dateTime": "2032-03-31T12:00:00+03:00"}},
    {"id": None}, {"id": []}, {"status": []}, {"status": "unknown"},
])
async def test_malformed_own_records_are_explicitly_skipped_and_not_successful_zero(db, mocker, change):
    invalid = event()
    invalid.update(change)
    with pytest.raises(stats.HistoryUnavailable):
        await history(mocker, db, [invalid])
    result = await history(mocker, db, [event("good"), invalid])
    assert result.skipped == 1 and len(result.items) == 1


@pytest.mark.asyncio
async def test_identical_duplicates_count_once_without_mutating_source(db, mocker):
    one = event()
    original = deepcopy(one)
    result = await history(mocker, db, [one, deepcopy(one), event("other")])
    assert len(result.items) == 2 and result.skipped == 0 and one == original


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["time", "owner", "title", "cancelled", "malformed"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_conflicting_duplicate_id_is_excluded_in_either_page_order(db, mocker, change, reverse):
    old, changed = event(), event()
    if change == "time":
        changed = event(start=NOW - timedelta(hours=5))
    elif change == "owner":
        changed["extendedProperties"]["private"]["telegram_chat_id"] = str(USER + 1)
    elif change == "title":
        changed["summary"] = "Клиент записан (CHANGED_PRIVATE_NAME)"
    elif change == "cancelled":
        changed["status"] = "cancelled"
    else:
        changed["end"] = None
    pair = [old, changed]
    if reverse:
        pair.reverse()
    result = await history(mocker, db, [event("stable"), *pair])
    assert len(result.items) == 1 and result.skipped == 1


@pytest.mark.asyncio
async def test_actual_persisted_no_show_applies_only_to_same_surviving_occurrence(db, mocker):
    marked = event("marked", start=NOW - timedelta(days=5))
    mocker.patch.object(attendance.calendar, "get_event", new=AsyncMock(return_value=marked))
    service = attendance.AttendanceService(db, clock=lambda: NOW)
    preview = await service.get_event(settings.ADMIN_IDS[0], marked["id"])
    await service.set_no_show(settings.ADMIN_IDS[0], marked["id"], no_show=True,
                             expected_version=preview.version, expected_start=preview.start,
                             expected_end=preview.end, expected_identity=preview.identity,
                             expected_calendar_key=preview.calendar_key)
    result = await history(mocker, db, [marked, deepcopy(marked), event("held")])
    summary = stats.summarize(result, *stats.preset_range(result, None))
    assert summary.past_count == summary.no_show_count == 1
    assert summary.first_start == result.items[0].start and summary.last_start == result.items[-1].start
    renamed = deepcopy(marked)
    renamed["summary"] = "Клиент записан (RENAMED_PRIVATE_NAME)"
    refreshed = await history(mocker, db, [renamed])
    assert not refreshed.items[0].no_show
    removed = await history(mocker, db, [])
    assert removed.first_date is None and removed.items == ()


@pytest.mark.asyncio
async def test_no_show_can_be_first_date_and_only_appointment_in_period(db, mocker):
    mocker.patch.object(stats, "marked_occurrences", return_value=frozenset({"missed"}))
    result = await history(mocker, db, [event("missed", start=NOW - timedelta(days=5))])
    summary = stats.summarize(result, *stats.preset_range(result, None))
    assert summary.past_count == 0 and summary.no_show_count == 1
    assert summary.first_start == summary.last_start == result.items[0].start


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["calendar", "attendance"])
async def test_storage_or_calendar_error_never_yields_zero_or_private_exception(db, mocker, caplog, source):
    mocker.patch.object(stats, "list_events", new=AsyncMock(return_value=[event()]))
    if source == "calendar":
        stats.list_events.side_effect = transport.CalendarServiceError("PRIVATE_PROVIDER_PAYLOAD")
    else:
        mocker.patch.object(stats, "marked_occurrences", side_effect=DatabaseOperationError("PRIVATE_DB_PAYLOAD"))
    with pytest.raises(stats.HistoryUnavailable) as caught:
        await stats.load_history(db, USER, NOW)
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb)) + caplog.text
    assert "PRIVATE_PROVIDER_PAYLOAD" not in rendered and "PRIVATE_DB_PAYLOAD" not in rendered
    assert caught.value.__suppress_context__


@pytest.mark.asyncio
async def test_history_fetch_has_real_cancellable_timeout(db, mocker):
    cancelled = asyncio.Event()

    async def stalled(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    mocker.patch.object(stats, "list_events", side_effect=stalled)
    mocker.patch.object(stats, "HISTORY_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(stats.HistoryUnavailable):
        await stats.load_history(db, USER, NOW)
    assert cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id,now", [(True, NOW), (0, NOW), (USER, NOW.replace(tzinfo=None))])
async def test_invalid_caller_or_clock_never_reaches_calendar(db, mocker, chat_id, now):
    fetch = mocker.patch.object(stats, "list_events", new_callable=AsyncMock)
    with pytest.raises(stats.HistoryUnavailable):
        await stats.load_history(db, chat_id, now)
    fetch.assert_not_awaited()


@pytest.mark.parametrize("raw,expected", [("29.02.2032", date(2032, 2, 29)), ("2032-02-29", date(2032, 2, 29)),
                                           (" 01.01.2020 ", date(2020, 1, 1))])
def test_parse_dates(raw, expected):
    assert stats.parse_date(raw) == expected


@pytest.mark.parametrize("raw", ["29.02.2031", "31.04.2032", "01.01.0000", "1.2.2032", "2032-2-01",
                                 "20320331", "2032-W13-3", "2032-03-31T12:00:00", "PRIVATE_TEXT", None])
def test_invalid_dates_are_safe_and_strict(raw):
    with pytest.raises(stats.PeriodRejected) as caught:
        stats.parse_date(raw)
    assert "ДД.ММ.ГГГГ" in str(caught.value) and "PRIVATE_TEXT" not in str(caught.value)


@pytest.mark.parametrize("months,expected", [(1, date(2032, 2, 29)), (3, date(2031, 12, 31)),
                                             (6, date(2031, 9, 30)), (12, date(2031, 3, 31)),
                                             (None, date(2010, 1, 1))])
def test_presets_subtract_calendar_months_including_leap_and_year_boundaries(months, expected):
    snapshot = stats.History(USER, NOW, date(2010, 1, 1), ())
    assert stats.preset_range(snapshot, months) == (expected, NOW.date())


def test_presets_clamp_to_first_appointment_and_handle_nonleap_february():
    snapshot = stats.History(USER, NOW.replace(year=2031), date(2010, 1, 1), ())
    assert stats.preset_range(snapshot, 1)[0] == date(2031, 2, 28)
    recent = stats.History(USER, NOW, date(2032, 3, 30), ())
    assert all(stats.preset_range(recent, months)[0] == recent.first_date for months in (1, 3, 6, 12, None))
    assert stats.preset_range(stats.History(USER, NOW, None, ()), None) is None


@pytest.mark.parametrize("start,end,message", [
    (date(2032, 2, 29), date(2032, 3, 31), "раньше первой встречи"),
    (date(2032, 3, 2), date(2032, 3, 1), "не позже"),
    (date(2032, 3, 1), date(2032, 4, 1), "будущие"),
    ("2032-03-01", date(2032, 3, 31), "ДД.ММ.ГГГГ"),
])
def test_invalid_periods_are_rejected(start, end, message):
    snapshot = stats.History(USER, NOW, date(2032, 3, 1), ())
    with pytest.raises(stats.PeriodRejected, match=message):
        stats.validate_period(snapshot, start, end)
    with pytest.raises(stats.PeriodRejected, match=message):
        stats.summarize(snapshot, start, end)


@pytest.mark.asyncio
async def test_inclusive_whole_end_day_uses_moscow_start_dates_and_now_cutoff(db, mocker):
    records = [
        event("before", start=datetime.fromisoformat("2032-03-01T20:59:59+00:00")),
        event("midnight", start=datetime.fromisoformat("2032-03-01T21:00:00+00:00")),
        event("late", start=datetime.fromisoformat("2032-03-02T23:59:59.999999+03:00")),
        event("next", start=datetime.fromisoformat("2032-03-03T00:00:00+03:00")),
        event("as-of", start=NOW - timedelta(hours=1), end=NOW),
        event("ongoing", start=NOW - timedelta(minutes=1)),
    ]
    snapshot = await history(mocker, db, records, now=NOW.astimezone(timezone.utc))
    one_day = stats.summarize(snapshot, date(2032, 3, 2), date(2032, 3, 2))
    assert one_day.past_count == 2 and one_day.no_show_count == 0
    assert one_day.first_start.hour == 0 and one_day.last_start.hour == 23
    today = stats.summarize(snapshot, NOW.date(), NOW.date())
    assert today.past_count == 1 and today.last_start == NOW - timedelta(hours=1)
    empty = stats.summarize(snapshot, date(2032, 3, 10), date(2032, 3, 20))
    assert empty == stats.Summary(0, 0, None, None)


@pytest.mark.asyncio
async def test_moscow_midnight_controls_current_date_even_when_utc_is_yesterday(db, mocker):
    now = datetime.fromisoformat("2032-03-31T21:10:00+00:00")
    snapshot = await history(mocker, db, [event()], now=now)
    assert snapshot.as_of.date() == date(2032, 4, 1)
    assert stats.preset_range(snapshot, None)[1] == date(2032, 4, 1)
    assert stats.summarize(snapshot, date(2032, 4, 1), date(2032, 4, 1)).past_count == 0


def test_summary_handles_unsorted_occurrences_without_counting_ongoing_or_out_of_range():
    def occurrence(days, *, missed=False, end=None):
        start = NOW - timedelta(days=days)
        return stats.Occurrence(start, end or start + timedelta(hours=1), missed)

    items = (occurrence(2, missed=True), occurrence(10), occurrence(5), occurrence(0))
    snapshot = stats.History(USER, NOW, items[1].start.date(), items)
    assert stats.summarize(snapshot, NOW.date() - timedelta(days=5), NOW.date()) == stats.Summary(
        1, 1, items[2].start, items[0].start,
    )
