"""Cadence-aware secondary consumers: read-only offers and durable mutations."""

import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import _clone_scenario_database

from appointment_bot import google_calendar_client, recurring_pauses as pauses, statistics
from appointment_bot.client_admin import ClientAdminRepository
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import Client, PendingReschedule, RecurringBooking, RecurringBookingSkip, RecurringPause
from appointment_bot.handlers import profile_edit_handlers
from appointment_bot.handlers.states import State
from appointment_bot.recurrence import rule_snapshot
from appointment_bot.rescheduling import RescheduleService
from appointment_bot.waitlist import WaitlistService


FIRST = dt.date(2030, 1, 7)


@pytest.fixture
def cadence_db(tmp_path, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "frequency.sqlite3")
    with db.get_session() as session:
        session.add(Client(chat_id=101, name="Synthetic"))
        session.commit()
    yield db
    db.engine.dispose()


def add_rule(db, *, twice=False, first=FIRST):
    with db.get_session() as session:
        row = RecurringBooking(
            chat_id=101, day_of_week=first.weekday(), time="12:00", anchor_date=first.isoformat(),
            interval_weeks=1 if twice else 2,
            second_day_of_week=(first + dt.timedelta(days=3)).weekday() if twice else None,
            second_time="15:00" if twice else None,
        )
        session.add(row)
        session.commit()
        return row.id


def interval(day, hour=12):
    start = DEFAULT_TIMEZONE.localize(dt.datetime.combine(day, dt.time(hour)))
    return start, start + dt.timedelta(hours=1)


@pytest.mark.parametrize("twice,offset,hour,excluded", [
    (False, 0, 12, True), (False, 7, 12, False), (False, 14, 12, True),
    (False, -14, 12, False), (True, 0, 12, True), (True, 3, 15, True),
    (True, 3, 12, False), (True, 10, 15, True),
])
def test_waitlist_reserves_exact_dates_and_both_weekly_slots(cadence_db, twice, offset, hour, excluded):
    add_rule(cadence_db, twice=twice)
    with cadence_db.get_session() as session:
        constraints = WaitlistService._constraints(session)
    assert constraints is not None
    assert WaitlistService._excluded(interval(FIRST + dt.timedelta(days=offset), hour), constraints, 202) is excluded


@pytest.mark.parametrize("twice", [False, True])
def test_pause_snapshot_keeps_cadence_after_detach_and_frees_only_for_other_clients(cadence_db, twice):
    rule_id = add_rule(cadence_db, twice=twice)
    with cadence_db.get_session() as session:
        rule = session.get(RecurringBooking, rule_id)
        snapshot = rule_snapshot(rule)
        session.add(RecurringPause(
            chat_id=101, rule_id=rule_id, rule_day=rule.day_of_week, rule_time=rule.time,
            from_on=FIRST.isoformat(), resume_on=(FIRST + dt.timedelta(days=20)).isoformat(),
            operation="a" * 32, phase="active", payload=json.dumps({"rule": snapshot, "targets": []}),
        ))
        session.commit()
        constraints = WaitlistService._constraints(session)
    chosen = interval(FIRST + dt.timedelta(days=3), 15) if twice else interval(FIRST + dt.timedelta(days=14))
    assert not WaitlistService._excluded(chosen, constraints, 202)
    assert WaitlistService._excluded(chosen, constraints, 101)
    with cadence_db.get_session() as session:
        rule = session.get(RecurringBooking, rule_id)
        if twice:
            rule.second_time = "16:00"
            chosen = interval(FIRST + dt.timedelta(days=3), 16)
        else:
            rule.anchor_date = (FIRST + dt.timedelta(days=7)).isoformat()
            chosen = interval(FIRST + dt.timedelta(days=7))
        session.commit()
        stale_constraints = WaitlistService._constraints(session)
    assert WaitlistService._excluded(chosen, stale_constraints, 202)


def test_legacy_weekly_pause_does_not_suppress_new_cadence():
    rule = {"chat_id": 101, "id": 1, "day_of_week": FIRST.weekday(), "time": "12:00"}
    row = {"chat_id": 101, "rule_id": 1, "rule_day": rule["day_of_week"], "rule_time": "12:00",
           "from_on": FIRST.isoformat(), "resume_on": (FIRST + dt.timedelta(days=20)).isoformat()}
    assert pauses.pause_matches(row, rule, FIRST)
    assert not pauses.pause_matches(row, {**rule, "interval_weeks": 2, "anchor_date": FIRST.isoformat()}, FIRST)


@pytest.mark.parametrize("field,value", [
    ("interval_weeks", 1), ("anchor_date", (FIRST + dt.timedelta(days=14)).isoformat()),
])
def test_client_deletion_confirmation_detects_cadence_change(cadence_db, field, value):
    rule_id = add_rule(cadence_db)
    with cadence_db.get_session() as session:
        before = ClientAdminRepository(session).snapshot(101)
        setattr(session.get(RecurringBooking, rule_id), field, value)
        session.commit()
        assert ClientAdminRepository(session).snapshot(101) != before


def test_client_deletion_confirmation_detects_second_slot_change(cadence_db):
    rule_id = add_rule(cadence_db, twice=True)
    with cadence_db.get_session() as session:
        before = ClientAdminRepository(session).snapshot(101)
        session.get(RecurringBooking, rule_id).second_time = "16:00"
        session.commit()
        assert ClientAdminRepository(session).snapshot(101) != before


@pytest.mark.asyncio
@pytest.mark.parametrize("twice", [False, True])
async def test_client_profile_settings_describe_full_cadence_without_calendar(cadence_db, monkeypatch, twice):
    add_rule(cadence_db, twice=twice)
    snapshot = statistics.client_snapshot(cadence_db, 101)
    assert snapshot.interval_weeks == (1 if twice else 2)
    assert snapshot.anchor_date == FIRST.isoformat()
    denied = AsyncMock(side_effect=AssertionError("Profile settings must not read Calendar"))
    monkeypatch.setattr(google_calendar_client, "get_valid_token", denied)
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(message=message, effective_message=message, callback_query=None,
                             effective_user=SimpleNamespace(id=101),
                             effective_chat=SimpleNamespace(id=101, type="private"))
    context = SimpleNamespace(user_data={}, bot_data={"db": cadence_db})
    assert await profile_edit_handlers.show_settings(update, context) is State.EDIT_INFO_MENU
    text = message.reply_text.await_args.args[0]
    assert ("Два раза в неделю" if twice else "Раз в две недели") in text
    assert "12:00" in text
    assert ("15:00" if twice else "07.01.2030") in text
    denied.assert_not_awaited()
    assert statistics.client_snapshot(cadence_db, 101) == snapshot


@pytest.mark.parametrize("twice,offset,hour,source_rule,expected", [
    (True, 3, 15, None, True), (True, 10, 15, None, True),
    (False, 14, 12, None, True), (False, 7, 12, None, False),
    (False, 14, 12, "different-rule", False),
])
def test_rescheduling_records_skip_for_exact_occurrence_only(cadence_db, twice, offset, hour, source_rule, expected):
    rule_id = add_rule(cadence_db, twice=twice)
    day = FIRST + dt.timedelta(days=offset)
    start, end = interval(day, hour)
    data = {"source": {"start": {"dateTime": start.isoformat()}, "end": {"dateTime": end.isoformat()},
                       "extendedProperties": {"private": {"recurring_subscription_id": source_rule or str(rule_id)}}},
            # This focused phase test still needs the operation identity that
            # a real RescheduleService.start always persists in its journal.
            "operation": "a" * 32, "skip": None, "skip_created": False}
    with cadence_db.get_session() as session:
        session.add(PendingReschedule(chat_id=101, payload=json.dumps(data)))
        session.commit()
    RescheduleService(cadence_db)._prepare_release(101, data)
    with cadence_db.get_session() as session:
        assert (session.get(RecurringBookingSkip, (rule_id, day.isoformat())) is not None) is expected
        stored = json.loads(session.get(PendingReschedule, 101).payload)
    assert stored["phase"] == "release" and stored["skip_created"] is expected
    assert stored["operation"] == data["operation"]


def automatic(scenario, event_id, rule_id, *, days, hour=12):
    scenario.calendar.add_slot(event_id, days=days, hour=hour)
    event = scenario.calendar.events[event_id]
    event["summary"] = "Клиент записан — Synthetic"
    event["extendedProperties"] = {"private": {"telegram_chat_id": "101", "booking_origin": "recurring",
                                              "recurring_subscription_id": str(rule_id)}}
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("twice", [False, True])
async def test_pause_cancels_only_confirmed_occurrences_and_persists_full_rule(booking_scenario, twice):
    scenario = booking_scenario
    first = dt.datetime.now(DEFAULT_TIMEZONE).date() + dt.timedelta(days=2)
    rule_id = add_rule(scenario.db, twice=twice, first=first)
    automatic(scenario, "first", rule_id, days=2)
    automatic(scenario, "second", rule_id, days=5 if twice else 16, hour=15 if twice else 12)
    automatic(scenario, "wrong-day-or-week", rule_id, days=6 if twice else 9)
    moved = automatic(scenario, "moved", rule_id, days=5 if twice else 16, hour=15 if twice else 12)
    moved["extendedProperties"]["private"]["reschedule_id"] = "synthetic"
    service = pauses.RecurringPauseService(scenario.db, scenario.booking)
    preview = await service.preview(101, first + dt.timedelta(days=24))
    assert len(preview["rule"]) == 7
    assert {item["id"] for item in preview["targets"]} == {"first", "second"}
    assert {item["id"] for item in preview["preserved"]} == {"wrong-day-or-week", "moved"}
    result = await service.apply(101, preview)
    assert result["cancelled"] == 2 and result["rule"] == preview["rule"]
    assert {event_id for event_id, _ in scenario.calendar.writes} == {"first", "second"}
    assert scenario.calendar.events["moved"]["summary"] != settings.FREE_SLOT_SUMMARY
    with scenario.db.get_session() as session:
        stored = session.get(RecurringPause, 101)
        assert tuple(json.loads(stored.payload)["rule"]) == preview["rule"]
        assert pauses.pause_for_date(session, session.get(RecurringBooking, rule_id), first)


@pytest.mark.asyncio
async def test_pause_recovery_rejects_frequency_change_with_unchanged_primary_slot(booking_scenario):
    scenario = booking_scenario
    first = dt.datetime.now(DEFAULT_TIMEZONE).date() + dt.timedelta(days=2)
    rule_id = add_rule(scenario.db, first=first)
    automatic(scenario, "first", rule_id, days=2)
    service = pauses.RecurringPauseService(scenario.db, scenario.booking)
    preview = await service.preview(101, first + dt.timedelta(days=24))
    with scenario.db.get_session() as session:
        rule = session.get(RecurringBooking, rule_id)
        session.add(RecurringPause(
            chat_id=101, rule_id=rule_id, rule_day=rule.day_of_week, rule_time=rule.time,
            from_on=preview["from_on"], resume_on=preview["resume_on"], operation="b" * 32,
            phase="releasing", payload=json.dumps({"rule": preview["rule"], "targets": preview["targets"]}),
        ))
        rule.interval_weeks = 1
        session.commit()
    result = await service.retry(101, "b" * 32)
    assert result["review_count"] == 1 and result["cancelled"] == 0
    assert scenario.calendar.writes == []
