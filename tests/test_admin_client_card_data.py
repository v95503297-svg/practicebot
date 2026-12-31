"""Client-card read models and move availability use strict identity and time bounds."""

import datetime as dt
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import Table
from sqlalchemy import event as sqlalchemy_event

from appointment_bot import appointment_history, client_card, meeting_history
from appointment_bot.admin_booking import AdminBookingRejected
from appointment_bot.config import DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD
from appointment_bot.database_models import BlockedUser, Client, RecurringBooking, RecurringPause


@contextmanager
def _selected_tables(db):
    """Count table reads only; do not retain SQL parameters or profile contents."""
    tables = []
    def capture(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            compiled = context.compiled.statement
            sources = compiled.get_final_froms() if hasattr(compiled, "get_final_froms") else ()
            if len(sources) == 1 and isinstance(sources[0], Table):
                tables.append(sources[0].name)
            else:
                match = re.search(r"\bFROM\s+([a-z_]+)", statement, re.IGNORECASE)
                tables.append(match[1].lower() if match else "unknown")
    sqlalchemy_event.listen(db.engine, "before_cursor_execute", capture)
    try:
        yield tables
    finally:
        sqlalchemy_event.remove(db.engine, "before_cursor_execute", capture)


@pytest.mark.parametrize("reader", [client_card.check_access, client_card.snapshot, client_card.load_history])
@pytest.mark.parametrize("admin_id, client_id", [(99999, 101), (1001, -1), (1001, True), (1001, 2**63)])
def test_light_and_full_checks_authorize_before_opening_database(reader, admin_id, client_id):
    db = Mock()
    with pytest.raises(AdminBookingRejected):
        reader(db, admin_id, client_id)
    db.get_session.assert_not_called()


def test_light_check_reads_only_profile_and_block_and_full_snapshot_keeps_contract(booking_scenario):
    db = booking_scenario.db
    with db.get_session() as session, session.begin():
        generation = meeting_history.ensure_profile(session, 101).generation
    with _selected_tables(db) as tables:
        light = client_card.check_access(db, 1001, 101)
    assert Counter(tables) == {"clients": 1}
    assert set(light) == {"client", "blocked"}
    with _selected_tables(db) as tables:
        full = client_card.snapshot(db, 1001, 101, light["client"])
    assert Counter(tables) == {"clients": 1, "recurring_bookings": 1,
                               "recurring_pauses": 1, "client_archives": 1, "pending_reschedules": 1}
    assert full == {**light, "generation": generation, "schedule": "Нет регулярной записи.", "pause": None,
                    "second_reminder_hours": None, "archived": False, "archive_version": None, "needs_review": False}


@pytest.mark.parametrize("include_settings", [False, True])
@pytest.mark.parametrize("blocked", [False, True])
def test_card_access_selects_only_needed_scalars_without_orm_rows(booking_scenario, include_settings, blocked):
    db = booking_scenario.db
    with db.get_session() as session, session.begin():
        session.get(Client, 101).second_reminder_hours = .25
        if blocked:
            session.add(BlockedUser(chat_id=101, blocked_by=1001))
    columns = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        columns.append([column[0] for column in cursor.description or ()])

    sqlalchemy_event.listen(db.engine, "after_cursor_execute", capture)
    try:
        with db.get_session() as session:
            result = client_card._access(session, 101, None, include_settings=include_settings)
            assert not session.identity_map
    finally:
        sqlalchemy_event.remove(db.engine, "after_cursor_execute", capture)
    assert len(columns) == 1
    assert set(columns[0]) == {"chat_id", "name", "telegram_contact", "reminder_hours", "blocked"} | (
        {"second_reminder_hours", "generation"} if include_settings else set())
    assert result["blocked"] is blocked
    assert (result.get("second_reminder_hours") == .25) is include_settings
    assert set(result["client"]) == {"chat_id", "name", "telegram_contact", "reminder_hours"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "blocked", "profile"])
async def test_card_load_rechecks_client_after_calendar_await(booking_scenario, monkeypatch, change):
    db = booking_scenario.db
    profile = client_card.check_access(db, 1001, 101)["client"]

    async def read(client_id):
        with db.get_session() as session, session.begin():
            if change == "deleted":
                session.delete(session.get(Client, client_id))
            elif change == "blocked":
                session.add(BlockedUser(chat_id=client_id, blocked_by=1001))
            else:
                session.get(Client, client_id).name = "Changed synthetic profile"
        return []

    monkeypatch.setattr(client_card.calendar, "get_raw_user_appointments", read)
    if change == "blocked":
        result = await client_card.load(db, 1001, 101, expected_client=profile)
        assert result["blocked"] is True  # Blocking still permits the read-only card.
    else:
        with pytest.raises(AdminBookingRejected):
            await client_card.load(db, 1001, 101, expected_client=profile)


@pytest.mark.asyncio
async def test_card_load_reads_schedule_archive_and_single_last_meeting_without_full_history(booking_scenario, monkeypatch):
    db = booking_scenario.db
    with _selected_tables(db) as tables:
        async def read(client_id):
            assert client_id == 101
            assert Counter(tables) == {"clients": 1}
            return []
        monkeypatch.setattr(client_card.calendar, "get_raw_user_appointments", read)
        data = await client_card.load(db, 1001, 101)
    assert Counter(tables) == {
        "clients": 4, "recurring_bookings": 1, "recurring_pauses": 1,
        "client_archives": 1, "pending_reschedules": 1, "meeting_records": 1,
    }
    assert len(tables) == 9
    assert data["appointments"] == [] and not data["calendar_unavailable"]
    assert "history" not in data
    assert data["therapy"] == {kind: {"count": 0, "titles": ()} for kind in ("goals", "practices")}


@pytest.mark.asyncio
async def test_move_options_rechecks_access_without_reading_schedule_or_history(booking_scenario, monkeypatch):
    db = booking_scenario.db
    source = booking_scenario.calendar.add_slot("source", days=2)
    source["summary"] = "Клиент записан (Synthetic)"
    source["extendedProperties"]["private"] = {"telegram_chat_id": "101"}
    profile = client_card.check_access(db, 1001, 101)["client"]
    with _selected_tables(db) as tables:
        async def read(*args, **kwargs):
            assert Counter(tables) == {"clients": 1}
            return {}
        monkeypatch.setattr(client_card.calendar, "get_free_slots_for_date_range", read)
        assert await client_card.move_options(db, 1001, 101, profile, source) == {}
    assert Counter(tables) == {"clients": 2}
    assert len(tables) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("admin_id, client_id", [(99999, 101), (1001, -1), (1001, True), (1001, 2**63)])
async def test_card_denies_invalid_actor_or_target_before_reading_database(admin_id, client_id):
    db = Mock()
    with pytest.raises(AdminBookingRejected):
        await client_card.load(db, admin_id, client_id)
    db.get_session.assert_not_called()


@pytest.mark.asyncio
async def test_changed_profile_is_rejected_before_calendar_read(booking_scenario, monkeypatch):
    read = AsyncMock()
    monkeypatch.setattr(client_card.calendar, "get_raw_user_appointments", read)
    with pytest.raises(AdminBookingRejected):
        await client_card.load(booking_scenario.db, 1001, 101, expected_client={"name": "stale"})
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_brief_failure_does_not_hide_calendar_or_claim_empty_therapy(booking_scenario, monkeypatch):
    from appointment_bot import therapy_goals
    monkeypatch.setattr(therapy_goals, "brief", Mock(side_effect=therapy_goals.GoalRejected("unavailable")))
    data = await client_card.load(booking_scenario.db, 1001, 101)
    text = client_card.render(data)
    assert data["therapy_unavailable"] and not data["calendar_unavailable"]
    assert "Не удалось загрузить цели и практики" in text
    assert "Цели пока не добавлены" not in text


@pytest.mark.asyncio
async def test_technical_admin_never_reads_therapy_brief(booking_scenario, monkeypatch):
    from appointment_bot import therapy_goals
    from appointment_bot.config import settings
    monkeypatch.setattr(settings, "ADMIN_IDS", [1001, 1002])
    reading = Mock(side_effect=AssertionError("therapy read forbidden"))
    monkeypatch.setattr(therapy_goals, "brief", reading)
    data = await client_card.load(booking_scenario.db, 1002, 101)
    assert "therapy" not in data and "Цели" not in client_card.render(data)
    reading.assert_not_called()


def test_history_contains_only_selected_clients_actions_with_two_local_reads(booking_scenario, monkeypatch):
    with booking_scenario.db.get_session() as session:
        appointment_history.record(session, 101, "booked", "owned", event_id="owned", new_start="2030-09-10T12:00:00+03:00")
        appointment_history.record(session, 202, "cancelled", "foreign", event_id="foreign", old_start="2030-10-10T12:00:00+03:00")
        session.commit()
    calendar_read = AsyncMock()
    monkeypatch.setattr(client_card.calendar, "get_raw_user_appointments", calendar_read)
    profile = client_card.check_access(booking_scenario.db, 1001, 101)["client"]
    with _selected_tables(booking_scenario.db) as tables:
        history = client_card.load_history(booking_scenario.db, 1001, 101, expected_client=profile)
    assert Counter(tables) == {"clients": 1, "appointment_activity": 1}
    assert len(tables) == 2
    calendar_read.assert_not_called()
    assert [item["event_id"] for item in history] == ["owned"]
    text = client_card.history_text(history)
    assert "Запись создана" in text and "10.09.2030 12:00" in text
    assert "10.10.2030" not in text
    assert "не подтверждение посещений" in text


@pytest.mark.asyncio
async def test_regular_schedule_and_pause_are_shown_without_changing_them(booking_scenario):
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    with booking_scenario.db.get_session() as session:
        rule = RecurringBooking(chat_id=101, day_of_week=0, time="12:00")
        session.add(rule)
        session.flush()
        session.add(RecurringPause(chat_id=101, rule_id=rule.id, rule_day=0, rule_time="12:00",
                                  from_on=today.isoformat(), resume_on=(today + dt.timedelta(days=7)).isoformat(),
                                  operation="synthetic", phase="active", payload="{}"))
        session.commit()
    loaded = await client_card.load(booking_scenario.db, 1001, 101)
    rendered = client_card.render(loaded)
    assert "Раз в неделю: Понедельник, 12:00" in rendered
    assert "перерыв действует" in rendered
    assert not booking_scenario.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("single_day", [False, True])
async def test_move_picker_preserves_lead_time_and_forwards_absence_filter(booking_scenario, monkeypatch, single_day):
    now = dt.datetime.now(DEFAULT_TIMEZONE)
    source = booking_scenario.calendar.add_slot("source", days=2)
    source.update(summary="Клиент записан (Synthetic)")
    source["extendedProperties"]["private"] = {"telegram_chat_id": "101"}

    def slot(event_id, start):
        return {"event_id": event_id, "etag": '"v1"', "time_str": start.strftime("%H:%M"),
                "start_obj": {"dateTime": start.isoformat()}, "end_obj": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()}}

    near = slot("near", now + dt.timedelta(hours=1))
    allowed = slot("allowed", now + dt.timedelta(hours=15))
    distant = slot("distant", now + dt.timedelta(days=40))
    day = allowed["start_obj"]["dateTime"][:10]
    read = AsyncMock(return_value={day: [near, allowed, distant]})
    monkeypatch.setattr(client_card.calendar, "get_free_slots_for_date_range", read)
    profile = client_card.snapshot(booking_scenario.db, 1001, 101)["client"]
    absence = SimpleNamespace(filter_slots=lambda slots: slots)
    slots = await client_card.move_options(booking_scenario.db, 1001, 101, profile, source,
                                          absence_service=absence, selected_date=day if single_day else None)
    assert [item["event_id"] for item in slots[day]] == ["allowed"]
    assert read.await_args.kwargs["absence_service"] is absence
    assert read.await_args.kwargs["include_recommendations"] is True
    assert read.await_args.kwargs["recommendation_excluded_event_id"] == "source"
    first, last = read.await_args.args
    if single_day:
        assert first == last == dt.date.fromisoformat(day)
    else:
        assert first == now.date()
        assert last == first + dt.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("selected_date", ["", "invalid", "2030-02-30", "20300910", "2030-09-10T12:00:00", 42,
                                          dt.date(2030, 9, 10), "past", "beyond-horizon"])
async def test_move_picker_rejects_invalid_selected_date_before_calendar_read(booking_scenario, monkeypatch, selected_date):
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    if selected_date == "past":
        selected_date = (today - dt.timedelta(days=1)).isoformat()
    elif selected_date == "beyond-horizon":
        selected_date = (today + dt.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD)).isoformat()
    source = booking_scenario.calendar.add_slot("source", days=2)
    source["summary"] = "Клиент записан (Synthetic)"
    source["extendedProperties"]["private"] = {"telegram_chat_id": "101"}
    profile = client_card.snapshot(booking_scenario.db, 1001, 101)["client"]
    read = AsyncMock()
    monkeypatch.setattr(client_card.calendar, "get_free_slots_for_date_range", read)

    with pytest.raises(AdminBookingRejected, match="Выберите дату переноса заново"):
        await client_card.move_options(booking_scenario.db, 1001, 101, profile, source, selected_date=selected_date)
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [0, MAX_MANUAL_BOOKING_DAYS_AHEAD - 1])
async def test_move_picker_accepts_both_horizon_boundaries(booking_scenario, monkeypatch, offset):
    day = dt.datetime.now(DEFAULT_TIMEZONE).date() + dt.timedelta(days=offset)
    source = booking_scenario.calendar.add_slot("source", days=2)
    source["summary"] = "Клиент записан (Synthetic)"
    source["extendedProperties"]["private"] = {"telegram_chat_id": "101"}
    profile = client_card.snapshot(booking_scenario.db, 1001, 101)["client"]
    read = AsyncMock(return_value={})
    monkeypatch.setattr(client_card.calendar, "get_free_slots_for_date_range", read)

    assert await client_card.move_options(booking_scenario.db, 1001, 101, profile, source, selected_date=day.isoformat()) == {}
    assert read.await_args.args == (day, day)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["block", "rename", "delete"])
async def test_single_day_move_picker_rechecks_client_after_calendar_await(booking_scenario, monkeypatch, change):
    source = booking_scenario.calendar.add_slot("source", days=2)
    source["summary"] = "Клиент записан (Synthetic)"
    source["extendedProperties"]["private"] = {"telegram_chat_id": "101"}
    profile = client_card.snapshot(booking_scenario.db, 1001, 101)["client"]

    async def read(*args, **kwargs):
        with booking_scenario.db.get_session() as session:
            if change == "block":
                session.add(BlockedUser(chat_id=101, blocked_by=1001))
            elif change == "rename":
                session.get(Client, 101).name = "Changed synthetic profile"
            else:
                session.delete(session.get(Client, 101))
            session.commit()
        return {}

    monkeypatch.setattr(client_card.calendar, "get_free_slots_for_date_range", read)
    day = dt.datetime.now(DEFAULT_TIMEZONE).date().isoformat()
    with pytest.raises(AdminBookingRejected):
        await client_card.move_options(booking_scenario.db, 1001, 101, profile, source, selected_date=day)
    assert not booking_scenario.calendar.writes


@pytest.mark.asyncio
async def test_blocked_client_does_not_get_move_availability(booking_scenario, monkeypatch):
    with booking_scenario.db.get_session() as session:
        session.add(BlockedUser(chat_id=101, blocked_by=1001))
        session.commit()
    profile = client_card.snapshot(booking_scenario.db, 1001, 101)["client"]
    read = AsyncMock()
    monkeypatch.setattr(client_card.calendar, "get_free_slots_for_date_range", read)
    with pytest.raises(AdminBookingRejected):
        await client_card.move_options(booking_scenario.db, 1001, 101, profile, {})
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["null-private", "list-private", "null-extended", "missing-id", "empty-id", "numeric-etag", "null-start"])
async def test_malformed_events_are_not_exposed_as_actionable_appointments(booking_scenario, monkeypatch, damage):
    good = booking_scenario.calendar.add_slot("good", days=2)
    good["summary"] = "Клиент записан (Synthetic)"
    good["extendedProperties"]["private"] = {"telegram_chat_id": "101"}
    bad = deepcopy(good)
    bad["id"] = "malformed"
    if damage == "null-private":
        bad["extendedProperties"]["private"] = None
    elif damage == "list-private":
        bad["extendedProperties"]["private"] = []
    elif damage == "null-extended":
        bad["extendedProperties"] = None
    elif damage == "missing-id":
        bad.pop("id")
    elif damage == "empty-id":
        bad["id"] = ""
    elif damage == "numeric-etag":
        bad["etag"] = 123
    else:
        bad["start"] = None
    monkeypatch.setattr(client_card.calendar, "get_raw_user_appointments", AsyncMock(return_value=[bad, good]))
    data = await client_card.load(booking_scenario.db, 1001, 101)
    assert [event["id"] for event in data["appointments"]] == ["good"]
    assert "Некоторые события" in client_card.render(data)
    with pytest.raises(AdminBookingRejected):
        await client_card.move_options(booking_scenario.db, 1001, 101, data["client"], bad)
