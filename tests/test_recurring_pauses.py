"""Real SQLite/Calendar HTTP pause protocol, without external connections."""

import asyncio
import datetime as dt
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import httpx
from alembic import command
from sqlalchemy import event as sql_event, text
from sqlalchemy.exc import OperationalError

from appointment_bot import recurring_pauses as pauses
from appointment_bot import google_calendar_client
from appointment_bot.calendar_colors import BOOKING_COLOR_ID, FREE_COLOR_PROPERTY
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database import Database
from appointment_bot.database_models import (
    BlockedUser, Client, NotificationOutbox, PendingReschedule, RecurringBooking, RecurringPause,
)
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.notifications import NotificationService
from appointment_bot.recurring_pauses import PauseRejected, RecurringPauseService, pause_for_date, pause_matches


@pytest_asyncio.fixture
async def pausing(booking_scenario, monkeypatch):
    scenario = booking_scenario
    now = [dt.datetime.now(DEFAULT_TIMEZONE)]
    monkeypatch.setattr(pauses, "_now", lambda: now[0])
    with scenario.db.get_session() as session:
        rule = RecurringBooking(chat_id=101, day_of_week=(now[0].date() + dt.timedelta(days=2)).weekday(), time="12:00")
        session.add(rule)
        session.commit()
        rule_id = rule.id
    service = RecurringPauseService(scenario.db, scenario.booking)
    return SimpleNamespace(scenario=scenario, service=service, now=now, rule_id=rule_id,
                           resume_on=now[0].date() + dt.timedelta(days=16))


def booked(case, event_id, *, days=2, origin="recurring", owner=101, rule_id=None, moved=False, hour=12):
    calendar = case.scenario.calendar
    calendar.add_slot(event_id, days=days, hour=hour)
    event = calendar.events[event_id]
    event["summary"] = "Клиент записан — synthetic"
    event["extendedProperties"] = {"private": {
        "telegram_chat_id": str(owner), "booking_origin": origin,
        "recurring_subscription_id": str(case.rule_id if rule_id is None else rule_id),
    }}
    if moved:
        event["extendedProperties"]["private"]["reschedule_id"] = "synthetic-transfer"
    return event


async def preview(case):
    return await case.service.preview(101, case.resume_on)


def save_pending(case, displayed):
    with case.scenario.db.get_session() as session:
        row = RecurringPause(
            chat_id=101, rule_id=case.rule_id, rule_day=displayed["rule"][1], rule_time="12:00",
            from_on=displayed["from_on"], resume_on=displayed["resume_on"], operation="a" * 32,
            phase="releasing", payload=json.dumps({"version": 1, "targets": displayed["targets"],
                                                   "preserved": displayed["preserved"]}),
        )
        session.add(row)
        session.commit()
    return "a" * 32


def test_pending_pause_pages_are_bounded_fresh_and_only_read_ids(booking_scenario):
    db = booking_scenario.db
    service = RecurringPauseService(db, booking_scenario.booking)
    with db.get_session() as session:
        session.add_all([RecurringPause(
            chat_id=chat_id, rule_id=chat_id, rule_day=1, rule_time="12:00",
            from_on="2030-01-01", resume_on="2030-02-01", operation=f"{chat_id:032x}",
            phase="releasing" if chat_id < 1105 else "active", payload="PRIVATE_NOT_READ",
        ) for chat_id in range(1000, 1106)])
        session.commit()
    columns = []

    def read(connection, cursor, statement, parameters, context, executemany):
        if cursor.description is not None:
            columns.append([column[0] for column in cursor.description])

    sql_event.listen(db.engine, "after_cursor_execute", read)
    try:
        assert service.pending_ids() == list(range(1000, 1100))
        assert service.pending_ids(after_id=1099, limit=10) == list(range(1100, 1105))
        assert service.pending_ids(after_id=1104, limit=10) == []
        assert service.pending_ids(limit=1000) == list(range(1000, 1100))
        assert service.pending_ids(limit=0) == []
    finally:
        sql_event.remove(db.engine, "after_cursor_execute", read)
    assert len(columns) == 5 and all(len(names) == 1 and "chat_id" in names[0] for names in columns)
    with db.get_session() as session:
        session.delete(session.get(RecurringPause, 1100))
        session.get(RecurringPause, 1101).phase = "review"
        session.get(RecurringPause, 1105).phase = "releasing"
        session.commit()
    assert service.pending_ids(after_id=1099, limit=10) == [1102, 1103, 1104, 1105]


@pytest.mark.asyncio
async def test_pause_does_not_release_session_that_starts_during_oauth(pausing, monkeypatch):
    case = pausing
    event = booked(case, "oauth-boundary")
    displayed = await preview(case)
    operation = save_pending(case, displayed)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    case.now[0] = start - dt.timedelta(seconds=1)
    tokens = 0

    async def token():
        nonlocal tokens
        tokens += 1
        if tokens == 2:  # GET remains timely; final PUT token wait crosses start.
            case.now[0] = start
        return "scenario-test-token"

    monkeypatch.setattr(google_calendar_client, "get_valid_token", token)
    result = await case.service.retry(101, operation)
    assert result["cancelled"] == 0 and result["review_count"] == 1
    assert not case.scenario.calendar.writes
    assert case.scenario.calendar.events[event["id"]] == event
    # Restart/retry does not turn review into a late release.
    restarted = RecurringPauseService(case.scenario.db, case.scenario.booking)
    result = await restarted.retry(101, operation)
    assert result["review_count"] == 1 and not case.scenario.calendar.writes


@pytest.mark.asyncio
async def test_preview_and_apply_preserve_manual_moved_wrong_rule_foreign_and_outside(pausing):
    case = pausing
    booked(case, "auto")
    booked(case, "auto-next", days=9)
    booked(case, "manual-first", origin="manual")
    booked(case, "moved", moved=True)
    booked(case, "other-rule", rule_id=case.rule_id + 100)
    booked(case, "wrong-hour", hour=13)
    booked(case, "foreign", owner=202)
    booked(case, "resume-boundary", days=16)
    before = deepcopy(case.scenario.calendar.events)
    displayed = await preview(case)
    assert {target["id"] for target in displayed["targets"]} == {"auto", "auto-next"}
    assert {target["id"] for target in displayed["preserved"]} == {"manual-first", "moved", "other-rule", "wrong-hour"}
    assert "synthetic" not in json.dumps(displayed)
    result = await case.service.apply(101, displayed)
    assert result["phase"] == "active" and result["cancelled"] == 2 and result["remaining"] == 0
    assert {event_id for event_id, _ in case.scenario.calendar.writes} == {"auto", "auto-next"}
    for event_id in before.keys() - {"auto", "auto-next"}:
        assert case.scenario.calendar.events[event_id] == before[event_id]
    with case.scenario.db.get_session() as session:
        rule = session.get(RecurringBooking, case.rule_id)
        assert pause_for_date(session, rule, case.now[0].date())
        assert pause_for_date(session, rule, case.resume_on - dt.timedelta(days=1))
        assert not pause_for_date(session, rule, case.resume_on)
    assert await case.service.retry(101, result["operation"]) == result
    assert len(case.scenario.calendar.writes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_colour,expected_colour", [("9", "9"), ("2", "2"),
                                                          ("default", None), (None, None)])
async def test_pause_restores_original_free_colour_and_drops_booking_metadata(pausing, saved_colour, expected_colour):
    event = booked(pausing, "auto")
    event["colorId"] = BOOKING_COLOR_ID
    if saved_colour is not None:
        event["extendedProperties"]["private"][FREE_COLOR_PROPERTY] = saved_colour

    result = await pausing.service.apply(101, await preview(pausing))

    assert result["phase"] == "active" and result["cancelled"] == 1
    released = pausing.scenario.calendar.events["auto"]
    assert released["summary"] == settings.FREE_SLOT_SUMMARY
    assert released.get("colorId") == expected_colour
    assert released.get("extendedProperties", {}).get("private") == {
        "meeting_history_operation": pausing.service._history_operation(result["operation"], "auto"),
    }
    assert len(pausing.scenario.calendar.writes) == 1


@pytest.mark.asyncio
async def test_partial_pause_reopened_from_database_restores_each_colour_without_repeating_writes(pausing, monkeypatch):
    monkeypatch.setattr(pauses, "RELEASE_BATCH_SIZE", 1)
    for event_id, days, colour in (("auto", 2, "9"), ("auto-next", 9, "2")):
        event = booked(pausing, event_id, days=days)
        event["colorId"] = BOOKING_COLOR_ID
        event["extendedProperties"]["private"][FREE_COLOR_PROPERTY] = colour
    result = await pausing.service.apply(101, await preview(pausing))
    assert result["phase"] == "releasing" and result["cancelled"] == 1
    assert pausing.scenario.calendar.events["auto"]["colorId"] == "9"
    assert pausing.scenario.calendar.events["auto-next"]["colorId"] == BOOKING_COLOR_ID

    reopened = Database(str(pausing.scenario.db.engine.url))
    try:
        recovered = await RecurringPauseService(reopened, pausing.scenario.booking).retry(101, result["operation"])
    finally:
        reopened.engine.dispose()
    assert recovered["phase"] == "active" and recovered["cancelled"] == 2
    assert pausing.scenario.calendar.events["auto"]["colorId"] == "9"
    assert pausing.scenario.calendar.events["auto-next"]["colorId"] == "2"
    assert [event_id for event_id, _ in pausing.scenario.calendar.writes] == ["auto", "auto-next"]


@pytest.mark.asyncio
@pytest.mark.parametrize("returned_colour", ["9", BOOKING_COLOR_ID])
async def test_lost_pause_response_confirms_only_the_expected_restored_colour(pausing, monkeypatch, returned_colour):
    event = booked(pausing, "auto")
    event["colorId"] = BOOKING_COLOR_ID
    event["extendedProperties"]["private"][FREE_COLOR_PROPERTY] = "9"

    async def lose_response(request):
        response = await pausing.scenario.calendar.handle(request)
        if request.method == "PUT":
            pausing.scenario.calendar.events["auto"]["colorId"] = returned_colour
            raise httpx.ReadTimeout("Synthetic response loss", request=request)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(lose_response), trust_env=False) as client:
        monkeypatch.setattr(google_calendar_client, "get_http_client", lambda: client)
        result = await pausing.service.apply(101, await preview(pausing))
    assert result["phase"] == ("active" if returned_colour == "9" else "releasing")
    assert result["cancelled"] == int(returned_colour == "9")
    assert result["remaining"] == int(returned_colour != "9")
    assert len(pausing.scenario.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["etag", "added", "rule", "removed"])
async def test_stale_preview_rejected_before_pause_or_calendar_write(pausing, change):
    case = pausing
    event = booked(case, "auto")
    displayed = await preview(case)
    if change == "etag":
        event["etag"] = '"changed"'
    elif change == "added":
        booked(case, "new-auto", days=9)
    elif change == "removed":
        del case.scenario.calendar.events["auto"]
    else:
        with case.scenario.db.get_session() as session:
            session.get(RecurringBooking, case.rule_id).time = "13:00"
            session.commit()
    with pytest.raises(PauseRejected):
        await case.service.apply(101, displayed)
    assert case.service.status(101) is None
    assert not case.scenario.calendar.writes


@pytest.mark.asyncio
async def test_initial_sql_commit_failure_cannot_release_calendar(pausing):
    case = pausing
    booked(case, "auto")
    displayed = await preview(case)

    def fail_insert(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO recurring_pauses"):
            raise OperationalError("synthetic statement", {}, RuntimeError("synthetic failure"))

    sql_event.listen(case.scenario.db.engine, "before_cursor_execute", fail_insert)
    try:
        with pytest.raises(OperationalError):
            await case.service.apply(101, displayed)
    finally:
        sql_event.remove(case.scenario.db.engine, "before_cursor_execute", fail_insert)
    assert not case.scenario.calendar.writes
    assert case.service.status(101) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("after_write", [False, True])
async def test_crash_reopens_fixed_journal_and_never_releases_twice(pausing, monkeypatch, after_write):
    case = pausing
    booked(case, "auto")
    booked(case, "auto-next", days=9)
    displayed = await preview(case)
    original_get = pauses.calendar.get_event
    if after_write:
        case.scenario.calendar.interrupt_after_write_id = "auto"
    else:
        monkeypatch.setattr(pauses.calendar, "get_event", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await case.service.apply(101, displayed)
    status = case.service.status(101)
    assert status["phase"] == "releasing" and status["remaining"] == 2
    with case.scenario.db.get_session() as session:
        assert pause_for_date(session, session.get(RecurringBooking, case.rule_id), case.now[0].date() + dt.timedelta(days=2))
    monkeypatch.setattr(pauses.calendar, "get_event", original_get)
    url = str(case.scenario.db.engine.url)
    case.scenario.db.engine.dispose()
    reopened = Database(url)
    try:
        recovered = RecurringPauseService(reopened, case.scenario.booking)
        result = await recovered.retry(101, status["operation"])
        assert result["phase"] == "active"
        assert result["already_absent"] == 0
        assert result["cancelled"] == 2
        assert [event_id for event_id, _ in case.scenario.calendar.writes] == ["auto", "auto-next"]
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["etag", "foreign", "manual", "moved", "interval", "free", "absent"])
async def test_recovery_rechecks_ownership_interval_and_fixed_etag(pausing, change):
    case = pausing
    event = booked(case, "auto")
    operation = save_pending(case, await preview(case))
    if change == "etag":
        event["etag"] = '"new-version"'
    elif change == "foreign":
        event["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif change == "manual":
        event["extendedProperties"]["private"]["booking_origin"] = "manual"
    elif change == "moved":
        event["extendedProperties"]["private"]["reschedule_id"] = "new-transfer"
    elif change == "interval":
        event["end"]["dateTime"] = (dt.datetime.fromisoformat(event["end"]["dateTime"]) + dt.timedelta(minutes=30)).isoformat()
    elif change == "free":
        event["summary"] = settings.FREE_SLOT_SUMMARY
        event["extendedProperties"] = {"private": {}}
    else:
        del case.scenario.calendar.events["auto"]
    result = await case.service.retry(101, operation)
    assert not case.scenario.calendar.writes
    assert result["already_absent"] == int(change in {"free", "absent"})
    assert result["review_count"] == int(change not in {"free", "absent"})


@pytest.mark.asyncio
async def test_network_retry_is_durable_backed_off_and_bounded(pausing, monkeypatch):
    case = pausing
    booked(case, "auto")
    displayed = await preview(case)
    get_event = AsyncMock(side_effect=pauses.calendar.CalendarServiceError("sensitive synthetic response"))
    monkeypatch.setattr(pauses.calendar, "get_event", get_event)
    result = await case.service.apply(101, displayed)
    assert result["phase"] == "releasing" and result["remaining"] == 1
    assert case.service.pending_ids() == [101]
    await case.service.retry(101, result["operation"])
    assert get_event.await_count == 1
    for _ in range(pauses.MAX_ATTEMPTS - 1):
        case.now[0] += dt.timedelta(hours=1)
        result = await case.service.retry(101, result["operation"])
    assert result["phase"] == "review" and result["review_count"] == 1
    assert get_event.await_count == pauses.MAX_ATTEMPTS
    assert case.service.pending_ids() == []
    with case.scenario.db.get_session() as session:
        assert "sensitive" not in session.get(RecurringPause, 101).payload


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["expiry", "past", "rule", "blocked", "deleted"])
async def test_recovery_never_writes_after_expiry_or_lost_local_authority(pausing, invalid):
    case = pausing
    booked(case, "auto")
    operation = save_pending(case, await preview(case))
    if invalid == "expiry":
        case.now[0] += dt.timedelta(days=16)
    elif invalid == "past":
        case.now[0] += dt.timedelta(days=3)
    else:
        with case.scenario.db.get_session() as session:
            if invalid == "rule":
                session.get(RecurringBooking, case.rule_id).time = "13:00"
            elif invalid == "blocked":
                session.add(BlockedUser(chat_id=101, blocked_by=999))
            elif invalid == "deleted":
                session.delete(session.get(Client, 101))
            session.commit()
    before = len(case.scenario.calendar.requests)
    result = await case.service.retry(101, operation)
    assert result["phase"] == "review" and result["remaining"] == 0
    assert len(case.scenario.calendar.requests) == before
    assert not case.scenario.calendar.writes
    assert case.service.pending_ids() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("during_read", [False, True])
async def test_pending_transfer_defers_pause_without_losing_confirmed_targets(pausing, monkeypatch, during_read):
    case = pausing
    event = booked(case, "auto")
    operation = save_pending(case, await preview(case))
    saved = case.service.status(101)
    original_get = pauses.calendar.get_event

    def begin_transfer():
        with case.scenario.db.get_session() as session:
            session.add(PendingReschedule(chat_id=101, payload="{}"))
            session.commit()

    if during_read:
        async def transfer_started(event_id):
            begin_transfer()
            return deepcopy(event)
        monkeypatch.setattr(pauses.calendar, "get_event", transfer_started)
    else:
        begin_transfer()
    requests_before = len(case.scenario.calendar.requests)
    result = await case.service.retry(101, operation)
    assert result == saved
    assert result["phase"] == "releasing" and result["remaining"] == 1 and result["review_count"] == 0
    assert not case.scenario.calendar.writes
    assert len(case.scenario.calendar.requests) == requests_before
    assert case.service.pending_ids() == [101]
    with case.scenario.db.get_session() as session:
        target = json.loads(session.get(RecurringPause, 101).payload)["targets"][0]
        assert "attempts" not in target and "due_at" not in target
        session.delete(session.get(PendingReschedule, 101))
        session.commit()
    monkeypatch.setattr(pauses.calendar, "get_event", original_get)
    result = await case.service.retry(101, operation)
    assert result["phase"] == "active" and result["cancelled"] == 1
    assert [event_id for event_id, _ in case.scenario.calendar.writes] == ["auto"]


@pytest.mark.asyncio
async def test_rule_change_during_get_rechecked_before_put(pausing, monkeypatch):
    case = pausing
    event = booked(case, "auto")
    operation = save_pending(case, await preview(case))

    async def changed(event_id):
        with case.scenario.db.get_session() as session:
            session.get(RecurringBooking, case.rule_id).time = "13:00"
            session.commit()
        return deepcopy(event)

    monkeypatch.setattr(pauses.calendar, "get_event", changed)
    result = await case.service.retry(101, operation)
    assert result["review_count"] == 1
    assert not case.scenario.calendar.writes


@pytest.mark.asyncio
async def test_postwrite_sql_failure_keeps_recoverable_journal(pausing):
    case = pausing
    booked(case, "auto")
    displayed = await preview(case)

    def fail_update(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE recurring_pauses"):
            raise OperationalError("synthetic statement", {}, RuntimeError("synthetic failure"))

    sql_event.listen(case.scenario.db.engine, "before_cursor_execute", fail_update)
    try:
        with pytest.raises(OperationalError):
            await case.service.apply(101, displayed)
    finally:
        sql_event.remove(case.scenario.db.engine, "before_cursor_execute", fail_update)
    assert len(case.scenario.calendar.writes) == 1
    saved = case.service.status(101)
    assert saved["phase"] == "releasing" and saved["remaining"] == 1
    recovered = await case.service.retry(101, saved["operation"])
    assert recovered["cancelled"] == 1 and recovered["already_absent"] == 0 and recovered["phase"] == "active"
    assert len(case.scenario.calendar.writes) == 1


@pytest.mark.asyncio
async def test_bounded_release_batch_and_stale_operation_cannot_expand_list(pausing, monkeypatch):
    case = pausing
    monkeypatch.setattr(pauses, "RELEASE_BATCH_SIZE", 1)
    booked(case, "auto")
    booked(case, "auto-next", days=9)
    result = await case.service.apply(101, await preview(case))
    assert result["cancelled"] == 1 and result["remaining"] == 1 and result["phase"] == "releasing"
    booked(case, "not-confirmed", days=9)
    with pytest.raises(PauseRejected):
        await case.service.retry(101, "stale-operation")
    result = await case.service.retry(101, result["operation"])
    assert result["cancelled"] == 2 and result["requested"] == 2
    assert [event_id for event_id, _ in case.scenario.calendar.writes] == ["auto", "auto-next"]
    assert case.scenario.calendar.events["not-confirmed"]["summary"].startswith("Клиент записан")


@pytest.mark.asyncio
async def test_terminal_summary_queue_failure_rolls_back_local_completion_only(pausing, monkeypatch):
    case = pausing
    booked(case, "auto")
    notifications = NotificationService(case.scenario.db)
    case.scenario.booking.notifications = notifications
    original = notifications.enqueue

    def fail_enqueue(*args, **kwargs):
        raise OperationalError("synthetic queue", {}, RuntimeError("synthetic failure"))

    monkeypatch.setattr(notifications, "enqueue", fail_enqueue)
    with pytest.raises(OperationalError):
        await case.service.apply(101, await preview(case))
    saved = case.service.status(101)
    assert saved["phase"] == "releasing" and saved["remaining"] == 1
    assert len(case.scenario.calendar.writes) == 1
    monkeypatch.setattr(notifications, "enqueue", original)
    recovered = await case.service.retry(101, saved["operation"])
    assert recovered["cancelled"] == 1 and recovered["already_absent"] == 0
    assert len(case.scenario.calendar.writes) == 1
    with case.scenario.db.get_session() as session:
        assert session.query(NotificationOutbox).count() >= 1


@pytest.mark.asyncio
async def test_competing_booking_at_write_preserved_by_etag(pausing):
    case = pausing
    booked(case, "auto")
    displayed = await preview(case)

    async def competitor(event_id, body):
        event = case.scenario.calendar.events[event_id]
        event["etag"] = '"competitor"'
        event["extendedProperties"]["private"]["telegram_chat_id"] = "202"

    case.scenario.calendar.before_write = competitor
    result = await case.service.apply(101, displayed)
    assert result["phase"] == "review"
    assert not case.scenario.calendar.writes
    assert case.scenario.calendar.events["auto"]["extendedProperties"]["private"]["telegram_chat_id"] == "202"


@pytest.mark.asyncio
async def test_empty_pause_saved_and_summary_outbox_deduplicated(pausing):
    case = pausing
    case.scenario.booking.notifications = NotificationService(case.scenario.db)
    result = await case.service.apply(101, await preview(case))
    assert result["phase"] == "active" and result["requested"] == 0
    await case.service.retry(101, result["operation"])
    with case.scenario.db.get_session() as session:
        rows = session.query(NotificationOutbox).all()
        assert len(rows) == len({101, settings.NOTIFY_USER_ID} - {None, 0})
        assert all(row.status == "pending" and row.subject_id == 101 for row in rows)
    with pytest.raises(PauseRejected):
        await case.service.preview(101, case.resume_on + dt.timedelta(days=1))


@pytest.mark.asyncio
async def test_expired_pending_journal_must_be_finalized_before_new_pause(pausing):
    case = pausing
    booked(case, "auto")
    operation = save_pending(case, await preview(case))
    case.now[0] += dt.timedelta(days=16)
    with pytest.raises(PauseRejected, match="проверку"):
        await case.service.preview(101, case.now[0].date() + dt.timedelta(days=2))
    assert case.service.pending_ids() == [101]
    result = await case.service.retry(101, operation)
    assert result["phase"] == "review" and not result["is_active"]
    fresh = await case.service.preview(101, case.now[0].date() + dt.timedelta(days=2))
    assert fresh["targets"] == []
    assert case.service.status(101)["operation"] == operation
    assert not case.scenario.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [0, -1, 366])
async def test_date_bounds_without_calendar_read(pausing, days):
    with pytest.raises(PauseRejected):
        await pausing.service.preview(101, pausing.now[0].date() + dt.timedelta(days=days))
    assert not pausing.scenario.calendar.requests


def test_pure_pause_helper_matches_snapshots_and_exact_boundaries():
    rule = {"id": 1, "chat_id": 101, "day_of_week": 2, "time": "12:00"}
    row = {"chat_id": 101, "rule_id": 1, "rule_day": 2, "rule_time": "12:00",
           "from_on": "2026-09-08", "resume_on": "2026-09-15"}
    assert pause_matches(row, rule, dt.date(2026, 9, 8))
    assert not pause_matches(row, rule, dt.date(2026, 9, 15))
    assert not pause_matches(row, {**rule, "time": "13:00"}, dt.date(2026, 9, 8))
    assert not pause_matches(row, {**rule, "chat_id": 202}, dt.date(2026, 9, 8))


def test_migration_preserves_rules_and_refuses_disabling_active_pause(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'pause-migration.sqlite3').as_posix()}")
    try:
        upgrade_database(db.engine, "0008_notification_indexes")
        with db.get_session() as session:
            # Seed the historical schema without today's extended ORM columns.
            session.execute(text("INSERT INTO recurring_bookings (chat_id, day_of_week, time) VALUES (101, 2, '12:00')"))
            session.commit()
        upgrade_database(db.engine, "0011_therapist_workspace")
        assert current_revision(db.engine) == "0011_therapist_workspace"
        with db.get_session() as session:
            assert session.query(RecurringBooking).one().time == "12:00"
            session.add(RecurringPause(chat_id=101, rule_id=1, rule_day=2, rule_time="12:00",
                                       from_on="2026-01-01", resume_on="2999-01-01", operation="b" * 32,
                                       phase="active", payload='{"version":1,"targets":[]}'))
            session.commit()
        with db.engine.connect() as connection:
            with pytest.raises(RuntimeError, match="expire"):
                command.downgrade(_make_config(connection), "0008_notification_indexes")
        with db.get_session() as session:
            session.get(RecurringPause, 101).resume_on = "2000-01-01"
            session.commit()
        with db.engine.connect() as connection:
            command.downgrade(_make_config(connection), "0008_notification_indexes")
        assert current_revision(db.engine) == "0008_notification_indexes"
        with db.get_session() as session:
            assert session.execute(text("SELECT count(*) FROM recurring_bookings")).scalar_one() == 1
    finally:
        db.engine.dispose()
