"""Calendar/DB summaries: privacy, period boundaries, partial failures and navigation."""

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy import event as sql_event
from sqlalchemy.exc import SQLAlchemyError
from telegram import Update

from appointment_bot import client_statistics as history_service, statistics as stats, texts
from appointment_bot import google_calendar_client as transport
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import Client, BlockedUser, RecurringBooking
from appointment_bot.handlers import statistics_handlers as handlers, constants as c, admin_panel_handlers as panel
from appointment_bot.handlers import client_statistics_handlers as client_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler
from appointment_bot.repositories import DatabaseOperationError

NOW = DEFAULT_TIMEZONE.localize(datetime(2030, 1, 15, 12))
USER_ID = 2001


def appointment(event_id="own", *, hours=1, duration=1, owner=USER_ID, summary="Клиент записан (Имя)", **extra):
    start = NOW + timedelta(hours=hours)
    return {
        "id": event_id, "summary": summary,
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(hours=duration)).isoformat()},
        "extendedProperties": {"private": {"telegram_chat_id": str(owner)}},
        **extra,
    }


def test_client_statistics_are_scoped_to_id_not_name_and_never_include_alter():
    events = [appointment(), appointment("past", hours=-2), appointment("other", owner=2002),
              appointment("alter", summary="📋 Alter: Имя"), appointment("unlinked", extendedProperties={}),
              appointment("cancelled", status="cancelled"), appointment("free", summary="Свободно"),
              appointment("personal", summary="Личная встреча")]
    original = deepcopy(events)
    result = stats.summarize_calendar(events, NOW, chat_id=USER_ID)
    assert result.past.count == 1 and result.upcoming.count == 1
    assert result.upcoming.alter == 0 and result.next_start == NOW + timedelta(hours=1)
    assert events == original


def test_therapist_counts_alter_and_bot_but_not_personal_or_cancelled_events():
    events = [appointment(duration=1.5), appointment("alter", hours=3, duration=2, summary="📋 Alter: Другой"),
              appointment("later", hours=24 * 8), appointment("personal", summary="Личная встреча"),
              appointment("free", summary="Свободно - Alter (онлайн)"),
              appointment("cancelled", status="cancelled"), appointment("past", hours=-3),
              appointment("past-alter", hours=-4, summary="Alter: Старый")]
    result = stats.summarize_calendar(events, NOW)
    assert (result.past.count, result.past.bot, result.past.alter) == (2, 1, 1)
    assert (result.upcoming.count, result.upcoming.bot, result.upcoming.alter) == (3, 2, 1)
    assert result.upcoming.seconds == 4.5 * 3600
    assert result.week.count == 2 and result.week.seconds == 3.5 * 3600
    assert stats.format_duration(result.upcoming.seconds) == "4 ч 30 мин"


def test_excluded_id_is_removed_from_every_aggregate_period_without_using_names():
    test_events = [
        appointment("test-past", hours=-4), appointment("test-missed", hours=-3, duration=1.5),
        appointment("test-ongoing", hours=-0.5), appointment("test-next", hours=1),
        appointment("test-later", hours=8 * 24, duration=2, summary="Клиент записан (Новое имя)"),
        appointment("test-malformed", start=None),
    ]
    real_events = [
        appointment("real-past", owner=USER_ID + 1, hours=-8, duration=1.5),
        appointment("real-missed", owner=USER_ID + 1, hours=-6, duration=2),
        appointment("real-ongoing", owner=USER_ID + 1, hours=-0.25, duration=0.5),
        appointment("same-name", owner=USER_ID + 1, hours=2, duration=1.5),
        appointment("ordinary-admin", owner=settings.ADMIN_IDS[0], hours=6 * 24, duration=2),
        appointment("alter", hours=8 * 24, duration=0.5, summary="Alter: Имя"),
    ]
    events = test_events + real_events
    original = deepcopy(events)
    result = stats.summarize_calendar(
        events, NOW, excluded_ids=frozenset({USER_ID}),
        no_show_ids=frozenset({"test-missed", "real-missed"}),
    )
    assert result.past == stats.PeriodTotals(1, 5400, 1, 0)
    assert result.no_shows == stats.PeriodTotals(1, 7200, 1, 0)
    assert result.upcoming == stats.PeriodTotals(3, 14400, 2, 1)
    assert result.week == stats.PeriodTotals(2, 12600, 2, 0)
    assert result.ongoing == 1 and result.next_start == NOW + timedelta(hours=2)
    assert result.skipped == 0
    personal = stats.summarize_calendar(
        events, NOW, chat_id=USER_ID, excluded_ids=frozenset({USER_ID}),
        no_show_ids=frozenset({"test-missed", "real-missed"}),
    )
    assert personal.past.count == personal.no_shows.count == personal.ongoing == 1
    assert personal.upcoming.count == 2 and personal.week.count == 1 and personal.skipped == 1
    assert events == original


@pytest.mark.parametrize("owner", [USER_ID, str(USER_ID)])
def test_statistics_exclusion_accepts_explicit_integer_or_string_owner(owner):
    source_event = appointment(extendedProperties={"private": {"telegram_chat_id": owner}})
    assert stats.is_excluded_statistics_event(source_event, frozenset({USER_ID}))


@pytest.mark.parametrize("properties", [
    None, {}, [], "invalid", {"private": None}, {"private": []}, {"private": "invalid"},
    {"private": {}}, {"private": {"telegram_chat_id": None}},
    {"private": {"telegram_chat_id": True}}, {"private": {"telegram_chat_id": float(USER_ID)}},
    {"private": {"telegram_chat_id": [USER_ID]}}, {"private": {"telegram_chat_id": {"id": USER_ID}}},
    {"private": {"telegram_chat_id": "invalid"}}, {"private": {"telegram_chat_id": f" {USER_ID} "}},
    {"private": {"telegram_chat_id": f"+{USER_ID}"}},
])
def test_unlinked_or_malformed_ownership_cannot_hide_same_name_real_appointments(properties):
    source_event = appointment(extendedProperties=properties)
    assert not stats.is_excluded_statistics_event(source_event, frozenset({USER_ID}))
    result = stats.summarize_calendar([source_event], NOW, excluded_ids=frozenset({USER_ID}))
    assert result.upcoming == stats.PeriodTotals(1, 3600, 1, 0)


def test_exclusion_never_treats_admin_role_or_alter_name_as_test_identity():
    events = [appointment("admin", owner=settings.ADMIN_IDS[0]),
              appointment("alter", summary="Alter: Имя"),
              appointment("same-name", owner=USER_ID + 1)]
    assert all(not stats.is_excluded_statistics_event(item, frozenset({USER_ID})) for item in events)
    assert stats.summarize_calendar(events, NOW, excluded_ids=frozenset({USER_ID})).upcoming.count == 3


def test_exclusion_policy_reads_only_explicit_configuration(mocker):
    configured = [USER_ID, USER_ID + 1]
    mocker.patch.object(settings, "STATISTICS_EXCLUDED_CHAT_IDS", configured)
    assert stats.excluded_statistics_chat_ids() == frozenset(configured)
    assert settings.ADMIN_IDS[0] not in stats.excluded_statistics_chat_ids()
    assert configured == [USER_ID, USER_ID + 1]


def test_half_open_windows_separate_finished_ongoing_and_future_and_deduplicate_ids():
    events = [appointment("lower", hours=-30 * 24), appointment("before-lower", hours=-30 * 24 - 1),
              appointment("ends-now", hours=-1), appointment("ongoing", hours=-0.5),
              appointment("starts-now", hours=0), appointment("upper", hours=30 * 24),
              appointment("week-boundary", hours=7 * 24)]
    result = stats.summarize_calendar(events + [events[-1]], NOW)
    assert result.past.count == 2 and result.ongoing == 1 and result.upcoming.count == 2
    assert result.week.count == 1 and result.next_start == NOW


@pytest.mark.parametrize("chat_id,held,missed", [(None, 1, 3), (USER_ID, 1, 1)])
def test_no_shows_reduce_only_ended_owned_sessions_and_remain_separate(chat_id, held, missed):
    events = [appointment("held", hours=-4), appointment("no-show", hours=-3),
              appointment("foreign", hours=-3, owner=USER_ID + 1),
              appointment("alter", hours=-3, summary="Alter: Другой"),
              appointment("ongoing", hours=-0.5), appointment("future", hours=1),
              appointment("cancelled", hours=-3, status="cancelled"),
              appointment("old", hours=-31 * 24), appointment("free", hours=-3, summary="Свободно")]
    original = deepcopy(events)
    no_show_ids = frozenset(event["id"] for event in events if event["id"] != "held") | {"deleted"}
    result = stats.summarize_calendar(events + [events[1]], NOW, chat_id=chat_id, no_show_ids=no_show_ids)
    assert result.past.count == held
    assert result.no_shows.count == missed
    assert result.no_shows.seconds == missed * 3600
    assert result.upcoming.count == result.ongoing == 1
    assert events == original


def test_legacy_calendar_statistics_constructor_defaults_to_no_marked_absences():
    empty = stats.PeriodTotals(0, 0, 0, 0)
    result = stats.CalendarStatistics(empty, empty, empty, 0, None, 0)
    assert result.no_shows == empty


def test_timezone_conversion_and_naive_calendar_values_use_configured_timezone():
    offset_event = appointment(start={"dateTime": "2030-01-15T10:00:00+00:00"}, end={"dateTime": "2030-01-15T11:00:00Z"})
    naive_event = appointment("naive", start={"dateTime": "2030-01-15T13:00:00"}, end={"dateTime": "2030-01-15T14:00:00"})
    result = stats.summarize_calendar([offset_event, naive_event], NOW)
    assert result.next_start == NOW + timedelta(hours=1) and result.upcoming.seconds == 7200
    with pytest.raises(ValueError):
        stats.summarize_calendar([], datetime(2030, 1, 15))


@pytest.mark.parametrize("extra", [{"start": None}, {"start": {"date": "2030-01-15"}},
                                  {"end": {}}, {"start": {"dateTime": "bad"}}, {"id": None}])
def test_incomplete_client_events_are_reported_as_skipped_not_counted(extra):
    result = stats.summarize_calendar([appointment(**extra)], NOW, chat_id=USER_ID)
    assert result.skipped == 1 and result.upcoming.count == 0 and result.next_start is None


@pytest.mark.parametrize("duration", [0, -1])
def test_invalid_duration_is_not_counted(duration):
    result = stats.summarize_calendar([appointment(duration=duration)], NOW)
    assert result.skipped == 1 and result.upcoming.seconds == 0


@pytest.mark.parametrize("chat_id", [None, USER_ID])
@pytest.mark.asyncio
async def test_calendar_fetch_is_bounded_and_client_query_is_server_filtered(chat_id, mocker):
    fetch = mocker.patch.object(stats, "list_events", new_callable=AsyncMock, return_value=[appointment()])
    result = await stats.calendar_statistics(NOW, chat_id=chat_id)
    assert result.upcoming.count == 1
    fetch.assert_awaited_once()
    assert fetch.await_args.kwargs["max_pages"] == stats.CALENDAR_MAX_PAGES
    params = fetch.await_args.args[0]
    assert params["timeMin"] == (NOW - timedelta(days=30)).isoformat()
    assert params["timeMax"] == (NOW + timedelta(days=30)).isoformat()
    assert params["singleEvents"] is True and params["showDeleted"] is False
    assert "description" not in params["fields"] and "attendees" not in params["fields"]
    assert "nextPageToken" in params["fields"]
    if chat_id is not None:
        assert params["privateExtendedProperty"] == f"telegram_chat_id={chat_id}"
    else:
        assert "privateExtendedProperty" not in params and "extendedProperties" not in params["fields"]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", [None, USER_ID])
async def test_configured_exclusion_reads_ownership_without_db_but_retains_personal_stats(chat_id, mocker):
    mocker.patch.object(settings, "STATISTICS_EXCLUDED_CHAT_IDS", [USER_ID])
    fetch = mocker.patch.object(stats, "list_events", new_callable=AsyncMock, return_value=[
        appointment("test", hours=1), appointment("real", owner=USER_ID + 1, hours=3),
    ])
    result = await stats.calendar_statistics(NOW, chat_id=chat_id)
    assert result.upcoming.count == 1
    assert result.next_start == NOW + timedelta(hours=1 if chat_id is not None else 3)
    params = fetch.await_args.args[0]
    assert "extendedProperties" in params["fields"]
    assert "description" not in params["fields"] and "attendees" not in params["fields"]
    if chat_id is None:
        assert "privateExtendedProperty" not in params
    else:
        assert params["privateExtendedProperty"] == f"telegram_chat_id={USER_ID}"


@pytest.mark.asyncio
async def test_configured_exclusion_keeps_real_no_show_counts_and_raw_attendance_inputs(db, mocker):
    from appointment_bot import attendance
    mocker.patch.object(settings, "STATISTICS_EXCLUDED_CHAT_IDS", [USER_ID])
    events = [appointment("test-missed", hours=-3),
              appointment("real-missed", hours=-4, owner=USER_ID + 1)]
    original = deepcopy(events)
    mocker.patch.object(stats, "list_events", new_callable=AsyncMock, return_value=events)
    marks = mocker.patch.object(attendance, "marked_occurrences", return_value=frozenset(
        {"test-missed", "real-missed"},
    ))
    result = await stats.calendar_statistics(NOW, db=db)
    assert result.past.count == 0 and result.no_shows == stats.PeriodTotals(1, 3600, 1, 0)
    marks.assert_called_once_with(db, events, now=NOW)
    assert events == original


@pytest.mark.asyncio
async def test_statistics_exclusion_does_not_hide_operational_day_or_week_bookings(mocker):
    from appointment_bot import therapist_schedule
    mocker.patch.object(settings, "STATISTICS_EXCLUDED_CHAT_IDS", [USER_ID])
    events = [appointment("test", hours=1), appointment("real", owner=USER_ID + 1, hours=3)]
    mocker.patch.object(therapist_schedule, "list_events", new_callable=AsyncMock, return_value=events)
    day = await therapist_schedule.load_day(NOW.date())
    week = await therapist_schedule.load_week(NOW.date())
    assert {item.event_id for item in day.appointments} == {"test", "real"}
    assert day.starts == 2 and day.busy_seconds == 7200 and day.gap_seconds == 3600
    assert week.count == week.bot_count == 2 and week.busy_seconds == 7200


@pytest.mark.asyncio
async def test_statistics_include_later_calendar_pages(mocker):
    request = httpx.Request("GET", "https://example.invalid/calendar")
    client = SimpleNamespace(get=AsyncMock(side_effect=[
        httpx.Response(200, request=request, json={"items": [appointment()], "nextPageToken": "page2"}),
        httpx.Response(200, request=request, json={"items": [appointment("second", hours=2)]}),
    ]))
    mocker.patch.object(transport, "get_valid_token", new_callable=AsyncMock, return_value="unit-test")
    mocker.patch.object(transport, "get_http_client", return_value=client)
    result = await stats.calendar_statistics(NOW, chat_id=USER_ID)
    assert result.upcoming.count == 2 and client.get.await_count == 2
    assert client.get.await_args.kwargs["params"]["pageToken"] == "page2"


@pytest.mark.asyncio
async def test_statistics_timeout_cancels_later_page_without_reporting_partial_counts(mocker):
    from appointment_bot import attendance

    request = httpx.Request("GET", "https://example.invalid/calendar")
    cancelled = asyncio.Event()

    async def fetch_page(*args, **kwargs):
        if "pageToken" not in kwargs["params"]:
            return httpx.Response(200, request=request, json={
                "items": [appointment()], "nextPageToken": "page2",
            })
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client = SimpleNamespace(get=AsyncMock(side_effect=fetch_page))
    mocker.patch.object(transport, "get_valid_token", new_callable=AsyncMock, return_value="unit-test")
    mocker.patch.object(transport, "get_http_client", return_value=client)
    mocker.patch.object(stats, "CALENDAR_TIMEOUT_SECONDS", 0.01)
    marks = mocker.patch.object(attendance, "marked_occurrences")
    lines = []
    await handlers._append_calendar(lines, NOW, db=Mock())
    assert cancelled.is_set() and client.get.await_count == 2
    assert lines == [handlers.CALENDAR_UNAVAILABLE]
    marks.assert_not_called()


@pytest.mark.asyncio
async def test_statistics_page_limit_rejects_partial_snapshot(mocker):
    from appointment_bot import attendance

    request = httpx.Request("GET", "https://example.invalid/calendar")
    client = SimpleNamespace(get=AsyncMock(side_effect=[
        httpx.Response(200, request=request, json={"items": [appointment()], "nextPageToken": "page2"}),
        httpx.Response(200, request=request, json={"items": [appointment("second")], "nextPageToken": "page3"}),
    ]))
    mocker.patch.object(transport, "get_valid_token", new_callable=AsyncMock, return_value="unit-test")
    mocker.patch.object(transport, "get_http_client", return_value=client)
    mocker.patch.object(stats, "CALENDAR_MAX_PAGES", 2)
    marks = mocker.patch.object(attendance, "marked_occurrences")
    with pytest.raises(transport.CalendarServiceError):
        await stats.calendar_statistics(NOW, db=Mock())
    assert client.get.await_count == 2
    marks.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_id", [None, USER_ID])
async def test_calendar_statistics_checks_marks_against_current_events_and_ownership(db, mocker, chat_id):
    from appointment_bot import attendance
    events = [appointment("held", hours=-2), appointment("missed", hours=-3),
              appointment("foreign", hours=-4, owner=USER_ID + 1)]
    fetch = mocker.patch.object(stats, "list_events", new_callable=AsyncMock, return_value=events)
    marks = mocker.patch.object(attendance, "marked_occurrences", return_value=frozenset({"missed", "foreign"}))
    result = await stats.calendar_statistics(NOW, chat_id=chat_id, db=db)
    marks.assert_called_once_with(db, events, now=NOW)
    assert result.past.count == 1
    assert result.no_shows.count == (2 if chat_id is None else 1)
    assert "extendedProperties" in fetch.await_args.args[0]["fields"]
    if chat_id is not None:
        assert fetch.await_args.args[0]["privateExtendedProperty"] == f"telegram_chat_id={USER_ID}"


@pytest.mark.asyncio
async def test_calendar_statistics_does_not_hide_attendance_database_failure(db, mocker):
    from appointment_bot import attendance
    mocker.patch.object(stats, "list_events", new_callable=AsyncMock, return_value=[appointment(hours=-2)])
    mocker.patch.object(attendance, "marked_occurrences", side_effect=DatabaseOperationError("Unavailable"))
    with pytest.raises(DatabaseOperationError):
        await stats.calendar_statistics(NOW, db=db)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "moved", "renamed", "reassigned", "cancelled", "deleted", "undo"])
async def test_persisted_no_show_is_not_subtracted_from_a_replaced_or_removed_occurrence(db, mocker, change):
    from appointment_bot import attendance
    marked = appointment("marked", hours=-5)
    events = [marked, appointment("held", hours=-3)]
    mocker.patch.object(attendance.calendar, "get_event", new_callable=AsyncMock, return_value=marked)
    mocker.patch.object(stats, "list_events", new_callable=AsyncMock, side_effect=lambda *args, **kwargs: events)
    service = attendance.AttendanceService(db, clock=lambda: NOW.timestamp())
    before = await service.get_event(settings.ADMIN_IDS[0], marked["id"])
    saved = await service.set_no_show(settings.ADMIN_IDS[0], marked["id"], no_show=True,
                                     expected_calendar_key=before.calendar_key,
                                     expected_version=before.version, expected_start=before.start,
                                     expected_end=before.end, expected_identity=before.identity)
    if change == "moved":
        marked["start"] = appointment(hours=-4)["start"]
        marked["end"] = appointment(hours=-4)["end"]
    elif change == "renamed":
        marked["summary"] = "Клиент записан (Другое имя)"
    elif change == "reassigned":
        marked["extendedProperties"]["private"]["telegram_chat_id"] = str(USER_ID + 1)
    elif change == "cancelled":
        marked["status"] = "cancelled"
    elif change == "deleted":
        events.remove(marked)
    elif change == "undo":
        await service.set_no_show(settings.ADMIN_IDS[0], marked["id"], no_show=False,
                                  expected_calendar_key=saved.calendar_key,
                                  expected_version=saved.version, expected_start=saved.start,
                                  expected_end=saved.end, expected_identity=saved.identity)
    result = await stats.calendar_statistics(NOW, db=db, chat_id=USER_ID)
    assert result.no_shows.count == (1 if change == "none" else 0)
    assert result.past.count == (2 if change in {"moved", "renamed", "undo"} else 1)
    if change == "reassigned":
        other = await stats.calendar_statistics(NOW, db=db, chat_id=USER_ID + 1)
        assert other.past.count == 1 and other.no_shows.count == 0


@pytest.fixture
def db(tmp_path, migrated_scenario_template):
    database = _clone_scenario_database(migrated_scenario_template, tmp_path / "statistics.sqlite3")
    with database.get_session() as session:
        session.add_all([
            Client(chat_id=USER_ID, name="Один", reminder_hours=3),
            Client(chat_id=USER_ID + 1, name="Два"),
            RecurringBooking(chat_id=USER_ID, day_of_week=1, time="13:00"),
            RecurringBooking(chat_id=USER_ID + 1, day_of_week=2, time="14:00"),
            RecurringBooking(chat_id=USER_ID + 2, day_of_week=3, time="15:00"),
            BlockedUser(chat_id=USER_ID + 1, blocked_by=settings.ADMIN_IDS[0]),
            BlockedUser(chat_id=USER_ID + 3, blocked_by=settings.ADMIN_IDS[0]),
        ])
        session.commit()
    yield database
    database.engine.dispose()


@pytest.mark.parametrize("empty", [False, True])
def test_database_counts_are_read_only_aggregate_and_exclude_blocked_or_orphan_rules(db, empty):
    if empty:
        with db.get_session() as session:
            for model in (RecurringBooking, BlockedUser, Client):
                session.query(model).delete(synchronize_session=False)
            session.commit()
    statements = []
    def record(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
    sql_event.listen(db.engine, "before_cursor_execute", record)
    try:
        expected = stats.TherapistSnapshot(0, 0, 0) if empty else stats.TherapistSnapshot(2, 2, 1)
        assert stats.therapist_snapshot(db) == expected
        assert len(statements) == 1 and statements[0].lower().count("count(") == 3
        assert stats.client_snapshot(db, USER_ID) == (None if empty else stats.ClientSnapshot(3, 1, "13:00"))
        assert stats.client_snapshot(db, USER_ID + 1) == (None if empty else stats.ClientSnapshot(0.25, 2, "14:00"))
        assert stats.client_snapshot(db, 99999) is None
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
    finally:
        sql_event.remove(db.engine, "before_cursor_execute", record)


@pytest.mark.parametrize("excluded,expected", [
    ([USER_ID], stats.TherapistSnapshot(2, 2, 1)),
    ([USER_ID + 1, USER_ID + 3], stats.TherapistSnapshot(2, 0, 2)),
    ([USER_ID, USER_ID + 1, USER_ID + 3], stats.TherapistSnapshot(1, 0, 1)),
])
def test_configured_database_exclusions_preserve_client_archive_history_and_ordinary_admin(
        db, mocker, excluded, expected):
    from appointment_bot import appointment_history
    from appointment_bot.database_models import ClientArchive
    from appointment_bot.repositories import ClientRepository
    admin_id = settings.ADMIN_IDS[0]
    with db.get_session() as session:
        session.add_all([
            Client(chat_id=admin_id, name="Обычный клиент-администратор"),
            RecurringBooking(chat_id=admin_id, day_of_week=4, time="16:00"),
            ClientArchive(chat_id=USER_ID, archived=1, version="a" * 32, updated_at=1, updated_by=admin_id),
        ])
        for action in ("booked", "cancelled", "rescheduled"):
            appointment_history.record(session, USER_ID, action, f"synthetic-{action}")
        session.commit()
    before = appointment_history.recent(db, USER_ID)
    mocker.patch.object(settings, "STATISTICS_EXCLUDED_CHAT_IDS", excluded)
    statements = []
    def record(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
    sql_event.listen(db.engine, "before_cursor_execute", record)
    try:
        assert stats.therapist_snapshot(db) == expected
        assert len(statements) == 1 and statements[0].lower().count("count(") == 3
        assert stats.client_snapshot(db, USER_ID) == stats.ClientSnapshot(3, 1, "13:00")
        assert appointment_history.recent(db, USER_ID) == before
        assert {item["action"] for item in before} == {"booked", "cancelled", "rescheduled"}
        with db.get_session() as session:
            total, _, clients = ClientRepository(session).get_clients_page(0, 10, archived=True)
            assert total == 1 and [item.chat_id for item in clients] == [USER_ID]
            total, _, clients = ClientRepository(session).get_clients_page(0, 10)
            assert total == 2 and {item.chat_id for item in clients} == {USER_ID + 1, admin_id}
            assert session.query(Client).count() == 3
            assert session.query(RecurringBooking).count() == 4
            assert session.query(BlockedUser).count() == 2
        assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
    finally:
        sql_event.remove(db.engine, "before_cursor_execute", record)


@pytest.mark.parametrize("call", [lambda db: stats.client_snapshot(db, USER_ID), stats.therapist_snapshot])
def test_database_errors_are_explicit_not_empty_statistics(db, call, mocker):
    mocker.patch.object(db, "get_session", side_effect=SQLAlchemyError("db unavailable"))
    with pytest.raises(DatabaseOperationError):
        call(db)


def scenario(db, *, admin=False, private=True):
    user_id = settings.ADMIN_IDS[0] if admin else USER_ID
    message = SimpleNamespace(text="/stats 99999", reply_text=AsyncMock())
    update = SimpleNamespace(message=message, effective_message=message, callback_query=None,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=user_id if private else -123, type="private" if private else "group"))
    context = SimpleNamespace(bot_data={"db": db}, user_data={c.UD_NAME: "Имя", "broadcast_message": "draft",
        c.UD_ADMIN_ACCESS: {"token": "old"}, c.UD_BOOKING_CONFIRM_TOKEN: "old"}, args=["99999"])
    return update, context


def client_history(*, chat_id=USER_ID, empty=False, no_show=False):
    items = () if empty else (
        history_service.Occurrence(NOW - timedelta(hours=3), NOW - timedelta(hours=2), False),
    )
    if no_show:
        items += (history_service.Occurrence(NOW - timedelta(hours=5), NOW - timedelta(hours=4), True),)
    return history_service.History(chat_id, NOW, min(item.start.date() for item in items) if items else None, items)


@pytest.mark.asyncio
async def test_client_report_uses_only_caller_id_clears_drafts_and_opens_period_controls(db, mocker):
    update, context = scenario(db)
    history = client_history()
    fetch = mocker.patch.object(history_service, "load_history", new_callable=AsyncMock, return_value=history)
    assert await handlers.show_client_statistics(update, context) == State.CLIENT_STATISTICS
    fetch.assert_awaited_once()
    assert fetch.await_args.args[:2] == (db, USER_ID)
    assert fetch.await_args.args[2].tzinfo is not None
    assert set(context.user_data) == {c.UD_NAME, c.UD_CLIENT_STATISTICS}
    assert context.user_data[c.UD_CLIENT_STATISTICS]["history"] is history
    message = update.message.reply_text.await_args
    assert "Записей в календаре: 1" in message.args[0]
    assert "Вторник, 13:00" not in message.args[0] and "Напоминания" not in message.args[0]
    assert "Учитываются только ваши записи" not in message.args[0] and "Alter" not in message.args[0]
    assert "не подтверждает посещение" in message.args[0] and "Имя" not in message.args[0]
    assert message.kwargs["protect_content"] is True and message.kwargs["parse_mode"] is None
    buttons = [button.text for row in message.kwargs["reply_markup"].inline_keyboard for button in row]
    assert "📅 Выбрать другой период" in buttons
    assert "Выбрать даты" not in buttons
    assert update.message.reply_text.await_args_list[0].kwargs["reply_markup"].remove_keyboard


@pytest.mark.asyncio
@pytest.mark.parametrize("excluded", [False, True])
async def test_personal_statistics_badge_does_not_remove_test_accounts_own_sessions(db, mocker, excluded):
    mocker.patch.object(settings, "STATISTICS_EXCLUDED_CHAT_IDS", [USER_ID] if excluded else [])
    update, context = scenario(db)
    mocker.patch.object(history_service, "load_history", new_callable=AsyncMock, return_value=client_history())
    await handlers.show_client_statistics(update, context)
    text = update.message.reply_text.await_args.args[0]
    assert "Записей в календаре: 1" in text
    assert ("Тестовый аккаунт: не учитывается в общей статистике." in text) == excluded


@pytest.mark.asyncio
@pytest.mark.parametrize("therapist", [False, True])
async def test_reports_show_presumed_held_and_marked_no_shows_separately(db, mocker, therapist):
    update, context = scenario(db, admin=therapist)
    data = stats.summarize_calendar([appointment("held", hours=-2), appointment("absent", hours=-3)], NOW,
                                    no_show_ids=frozenset({"absent"}))
    if therapist:
        fetch = mocker.patch.object(stats, "calendar_statistics", new_callable=AsyncMock, return_value=data)
    else:
        fetch = mocker.patch.object(history_service, "load_history", new_callable=AsyncMock,
                                   return_value=client_history(no_show=True))
    await (handlers.show_therapist_statistics if therapist else handlers.show_client_statistics)(update, context)
    text = update.message.reply_text.await_args.args[0]
    assert ("Предположительно проведено: 1" if therapist else "Записей в календаре: 2") in text
    assert ("Отмечено пропусков: 1" if therapist else "Из них отмечено пропусков: 1") in text
    if therapist:
        assert "без отметки пропуска" in text
    assert ("не подтверждают посещение" if therapist else "не подтверждает посещение") in text
    assert (fetch.await_args.kwargs["db"] if therapist else fetch.await_args.args[0]) is db


@pytest.mark.asyncio
@pytest.mark.parametrize("therapist", [False, True])
async def test_failed_attendance_lookup_never_claims_zero_absences_or_conducted_sessions(db, mocker, therapist, caplog):
    update, context = scenario(db, admin=therapist)
    if therapist:
        mocker.patch.object(stats, "calendar_statistics", new_callable=AsyncMock,
                            side_effect=DatabaseOperationError("PRIVATE client data"))
    else:
        mocker.patch.object(client_handlers, "datetime").now.return_value = NOW
        mocker.patch.object(history_service, "list_events", new_callable=AsyncMock,
                            return_value=[appointment(hours=-2)])
        mocker.patch.object(history_service, "marked_occurrences",
                            side_effect=DatabaseOperationError("PRIVATE client data"))
    await (handlers.show_therapist_statistics if therapist else handlers.show_client_statistics)(update, context)
    text = update.message.reply_text.await_args.args[0]
    assert (handlers.ATTENDANCE_UNAVAILABLE if therapist else client_handlers.CALENDAR_UNAVAILABLE) in text
    assert "Отмечено пропусков: 0" not in text and "Предположительно проведено:" not in text
    assert "Прошедших встреч без отметки пропуска:" not in text
    assert "PRIVATE" not in text and "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_new_client_gets_explicit_empty_history_without_registration_or_writes(db, mocker):
    update, context = scenario(db, admin=True)  # У этого ID нет профиля в тестовой базе.
    mocker.patch.object(history_service, "load_history", new_callable=AsyncMock,
                        return_value=client_history(chat_id=update.effective_user.id, empty=True))
    await handlers.show_client_statistics(update, context)
    text = update.message.reply_text.await_args.args[0]
    assert "Пока нет прошедших записей в календаре" in text
    assert "Введите имя" not in text and "Напоминания" not in text
    buttons = update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert len(buttons) == 1 and len(buttons[0]) == 1 and buttons[0][0].text == "⬅️ В мой профиль"
    assert stats.client_snapshot(db, update.effective_user.id) is None


@pytest.mark.asyncio
async def test_registered_client_without_past_statistics_can_still_open_cancelled_meetings(db, mocker):
    update, context = scenario(db)
    assert stats.client_snapshot(db, USER_ID) is not None
    mocker.patch.object(history_service, "load_history", new_callable=AsyncMock,
                        return_value=client_history(empty=True))
    await handlers.show_client_statistics(update, context)
    text = update.message.reply_text.await_args.args[0]
    assert "Пока нет прошедших записей в календаре" in text
    buttons = update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert [button.text for row in buttons for button in row] == ["🕘 Посмотреть список встреч", "⬅️ В мой профиль"]
    assert context.user_data[c.UD_CLIENT_STATISTICS]["has_profile"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [DatabaseOperationError, SQLAlchemyError])
async def test_history_profile_lookup_failure_is_safe_and_does_not_offer_broken_link(db, mocker, caplog, failure):
    update, context = scenario(db)
    mocker.patch.object(history_service, "load_history", new_callable=AsyncMock,
                        return_value=client_history(empty=True))
    mocker.patch.object(client_handlers, "_has_profile", side_effect=failure("PRIVATE client data"))
    await handlers.show_client_statistics(update, context)
    message = update.message.reply_text.await_args
    assert message.args[0] == client_handlers.PROFILE_UNAVAILABLE
    assert "PRIVATE" not in str(message) and "PRIVATE" not in caplog.text
    assert [button.text for row in message.kwargs["reply_markup"].inline_keyboard for button in row] == ["⬅️ В мой профиль"]
    assert context.user_data[c.UD_CLIENT_STATISTICS]["phase"] == "unavailable"


@pytest.mark.asyncio
async def test_therapist_report_has_aggregate_totals_no_client_names_and_schedule_keyboard(db, mocker):
    update, context = scenario(db, admin=True)
    data = stats.summarize_calendar([appointment(summary="Клиент записан (Секретное имя)"),
        appointment("alter", summary="Alter: Другое секретное имя", hours=3, duration=1.5)], NOW)
    mocker.patch.object(stats, "calendar_statistics", new_callable=AsyncMock, return_value=data)
    assert await handlers.show_therapist_statistics(update, context) == State.ADMIN_PANEL
    message = update.message.reply_text.await_args
    text = message.args[0]
    assert "Профилей в статистике: 2" in text and "правил незаблокированных клиентов: 1" in text
    assert "Через бота: 1 · Alter: 1" in text and "2 ч 30 мин" in text
    assert "секретное имя" not in text.lower() and "Секретное имя" not in text
    assert message.kwargs["reply_markup"] == panel.back_keyboard("schedule")
    assert message.kwargs["protect_content"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("admin,private,therapist", [(False, False, False), (True, False, False),
                                                    (False, True, True), (True, False, True)])
async def test_statistics_authorization_happens_before_any_reads(db, admin, private, therapist, mocker):
    update, context = scenario(db, admin=admin, private=private)
    database = mocker.patch.object(db, "get_session")
    fetch = mocker.patch.object(stats, "calendar_statistics", new_callable=AsyncMock)
    history_fetch = mocker.patch.object(history_service, "load_history", new_callable=AsyncMock)
    handler = handlers.show_therapist_statistics if therapist else handlers.show_client_statistics
    assert await handler(update, context) is None
    database.assert_not_called()
    fetch.assert_not_awaited()
    history_fetch.assert_not_awaited()
    assert "reply_markup" not in update.message.reply_text.await_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("therapist", [False, True])
@pytest.mark.parametrize("failed", ["database", "calendar", "both"])
async def test_partial_failure_preserves_available_statistics_without_fake_zeroes(db, therapist, failed, mocker):
    update, context = scenario(db, admin=therapist)
    mocker.patch.object(client_handlers, "datetime").now.return_value = NOW
    if therapist:
        fetch = mocker.patch.object(stats, "calendar_statistics", new_callable=AsyncMock,
                                   return_value=stats.summarize_calendar([], NOW))
    else:
        fetch = mocker.patch.object(history_service, "list_events", new_callable=AsyncMock,
                                   return_value=[appointment(hours=-2)])
    if failed in ("calendar", "both"):
        fetch.side_effect = transport.CalendarUnavailableError("not available")
    if failed in ("database", "both"):
        mocker.patch.object(stats if therapist else history_service,
                            "therapist_snapshot" if therapist else "marked_occurrences",
                            side_effect=DatabaseOperationError("db unavailable"))
    handler = handlers.show_therapist_statistics if therapist else handlers.show_client_statistics
    assert await handler(update, context) == (State.ADMIN_PANEL if therapist else State.CLIENT_STATISTICS)
    text = update.message.reply_text.await_args.args[0]
    if therapist:
        assert (handlers.CALENDAR_UNAVAILABLE in text) == (failed in ("calendar", "both"))
        assert ("Предстоящих записей: 0" in text) == (failed == "database")
        assert ("Профилей в статистике: 2" in text) == (failed == "calendar")
        assert context.user_data[c.UD_ADMIN_SECTION] == "schedule"
    else:
        # A history snapshot is unusable if either Calendar or attendance lookup failed.
        assert client_handlers.CALENDAR_UNAVAILABLE in text
        assert "Прошедших встреч без отметки пропуска:" not in text
        assert "Отмечено пропусков:" not in text and "Напоминания" not in text
        assert context.user_data[c.UD_CLIENT_STATISTICS]["history"] is None


def test_statistics_entries_work_from_every_state_and_after_restart():
    bot = SimpleNamespace(username="test_bot")
    conversation = build_conversation_handler()
    user = {"id": settings.ADMIN_IDS[0], "first_name": "Admin", "is_bot": False}
    for state in (None, *State):
        conversation._conversations[(user["id"], user["id"])] = state
        for text, handler in (("/stats", handlers.show_client_statistics), (texts.STATISTICS_TEXT, handlers.show_client_statistics),
                              (texts.LEGACY_STATISTICS_TEXT, handlers.show_client_statistics),
                              ("/admin_stats", panel.dispatch), (panel.STATISTICS, panel.dispatch)):
            message = {"message_id": 1, "date": 1, "text": text, "from": user,
                       "chat": {"id": user["id"], "type": "private"}}
            if text.startswith("/"):
                message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
            update = Update.de_json({"update_id": 1, "message": message}, bot)
            assert conversation.check_update(update)[2].callback is handler


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["/stats", texts.STATISTICS_TEXT, "/admin_stats", panel.STATISTICS])
async def test_real_conversation_statistics_exit_broadcast_and_old_yes_cannot_send(db, entry, mocker):
    bot = SimpleNamespace(username="test_bot", send_message=AsyncMock())
    _, context = scenario(db, admin=True)
    service = SimpleNamespace(create=Mock())
    context.bot_data["broadcast_service"] = service
    context.bot = bot
    context.application = SimpleNamespace(bot=bot, bot_data=context.bot_data)
    mocker.patch.object(stats, "calendar_statistics", new_callable=AsyncMock,
                        return_value=stats.summarize_calendar([], NOW))
    mocker.patch.object(history_service, "load_history", new_callable=AsyncMock,
                        return_value=client_history(chat_id=settings.ADMIN_IDS[0], empty=True))
    user = {"id": settings.ADMIN_IDS[0], "first_name": "Admin", "is_bot": False}
    conversation = build_conversation_handler()
    for text in ("/broadcast", "Сообщение клиентам", entry, "да"):
        message = {"message_id": 1, "date": 1, "text": text, "from": user,
                   "chat": {"id": user["id"], "type": "private"}}
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        update = Update.de_json({"update_id": 1, "message": message}, bot)
        check = conversation.check_update(update)
        assert check is not None
        await conversation.handle_update(update, context.application, check, context)
    service.create.assert_not_called()
    assert "broadcast_message" not in context.user_data
    expected_state = State.ADMIN_PANEL if entry in ("/admin_stats", panel.STATISTICS) else State.CLIENT_STATISTICS
    assert conversation._conversations[(user["id"], user["id"])] == expected_state
