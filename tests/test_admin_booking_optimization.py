"""Reuse a fresh calendar snapshot, never cache availability between actions."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, update

from appointment_bot import google_calendar_services as calendar
from appointment_bot import admin_booking
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database_models import (
    BlockedUser, Client, PendingRecurringOperation, PendingReschedule, RecurringPause,
)
from test_admin_booking_service import _regular, admin_case  # noqa: F401


@pytest.mark.asyncio
async def test_regular_confirmation_checks_both_dates_with_one_range_and_one_client_calendar_read(admin_case, mocker):
    case, gateway = admin_case, admin_case.s.calendar
    draft = _regular(case, "twice")
    first = gateway.slot(gateway.add_slot("first", days=2))
    second = gateway.slot(gateway.add_slot("second", days=5))
    dates = mocker.spy(calendar, "get_booking_calendar_events")
    appointments = mocker.spy(calendar, "get_raw_user_appointments")
    result = await case.scheduler.admin_book_recurring(909, 101, case.snapshot, draft, first, second)
    assert result.status == "success"
    dates.assert_awaited_once_with(gateway.today + dt.timedelta(days=1), gateway.today + dt.timedelta(days=5))
    appointments.assert_awaited_once_with(101, days_ahead=admin_booking.MAX_MANUAL_BOOKING_DAYS_AHEAD)


def _change_client(case, *changes, client_id=101):
    with case.s.db.get_session() as session, session.begin():
        for change in changes:
            if change == "deleted":
                session.delete(session.get(Client, client_id))
            elif change == "profile":
                session.get(Client, client_id).telegram_contact = "@changed"
            elif change == "blocked":
                session.add(BlockedUser(chat_id=client_id, blocked_by=909))
            elif change == "pending_move":
                session.add(PendingReschedule(chat_id=client_id, payload="private-unparsed-payload"))
            elif change == "pending_recurring":
                session.add(PendingRecurringOperation(chat_id=client_id, kind="replacement",
                                                      payload="private-unparsed-payload"))
            else:
                assert change in {"pause_active", "pause_releasing"}
                session.add(RecurringPause(chat_id=client_id, rule_id=1, rule_day=1, rule_time="12:00",
                                          from_on="2030-01-01", resume_on="2030-02-01", operation="x",
                                          phase=change.removeprefix("pause_"), payload="private-unparsed-payload"))


@pytest.mark.parametrize("changes, reason", [
    ((), None),
    (("pause_active",), None),
    (("deleted",), "Клиент удалён или заблокирован"),
    (("blocked", "pending_move", "pause_releasing", "profile"), "Клиент удалён или заблокирован"),
    (("pending_move", "pause_releasing", "profile"), "Дождитесь завершения переноса"),
    (("pending_recurring", "pause_releasing", "profile"), "Дождитесь завершения переноса"),
    (("pause_releasing", "profile"), "Сначала дождитесь проверки отмен"),
    (("profile",), "Данные клиента изменились"),
])
def test_guard_snapshot_uses_one_scalar_read_and_preserves_rejection_order(admin_case, changes, reason):
    case = admin_case
    _change_client(case, *changes)
    selected = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            selected.append((statement, {column[0] for column in cursor.description}))

    event.listen(case.s.db.engine, "after_cursor_execute", record)
    try:
        with case.s.db.get_session() as session:
            if reason is None:
                assert admin_booking._snapshot(session, 909, 101, case.snapshot) == case.snapshot
            else:
                with pytest.raises(admin_booking.AdminBookingRejected, match=reason):
                    admin_booking._snapshot(session, 909, 101, case.snapshot)
            assert not session.identity_map
    finally:
        event.remove(case.s.db.engine, "after_cursor_execute", record)
    assert len(selected) == 1
    statement, columns = selected[0]
    assert columns == {"chat_id", "name", "telegram_contact", "reminder_hours", "blocked", "pending",
                       "pause_chat_id", "pause_phase"}
    assert "payload" not in statement.lower() and "second_reminder_hours" not in statement.lower()
    assert not case.s.calendar.requests and not case.s.calendar.writes


def test_guard_snapshot_ignores_another_clients_pending_and_blocked_state(admin_case):
    case = admin_case
    _change_client(case, "blocked", "pending_move", "pending_recurring", "pause_releasing", client_id=202)
    with case.s.db.get_session() as session:
        assert admin_booking._snapshot(session, 909, 101, case.snapshot) == case.snapshot


def test_guard_snapshot_reads_current_profile_even_with_cached_orm_row(admin_case):
    case = admin_case
    with case.s.db.get_session() as session:
        cached = session.get(Client, 101)
        session.execute(update(Client).where(Client.chat_id == 101).values(telegram_contact="@changed")
                        .execution_options(synchronize_session=False))
        assert cached.telegram_contact == case.snapshot["telegram_contact"]
        with pytest.raises(admin_booking.AdminBookingRejected, match="Данные клиента изменились"):
            admin_booking._snapshot(session, 909, 101, case.snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["options", "book"])
@pytest.mark.parametrize("change, reason", [
    ("deleted", "Клиент удалён или заблокирован"),
    ("blocked", "Клиент удалён или заблокирован"),
    ("profile", "Данные клиента изменились"),
    ("pending_move", "Дождитесь завершения переноса"),
    ("pending_recurring", "Дождитесь завершения переноса"),
    ("pause_releasing", "Сначала дождитесь проверки отмен"),
])
async def test_guard_is_fresh_after_calendar_await(admin_case, monkeypatch, action, change, reason):
    case = admin_case
    slot = case.s.calendar.slot(case.s.calendar.add_slot("target"))
    original = calendar.get_raw_user_appointments

    async def read_and_change(chat_id):
        result = await original(chat_id)
        _change_client(case, change)
        return result

    monkeypatch.setattr(calendar, "get_raw_user_appointments", read_and_change)
    with pytest.raises(admin_booking.AdminBookingRejected, match=reason):
        if action == "options":
            await case.scheduler.admin_booking_options(909, 101, expected_client=case.snapshot)
        else:
            await case.scheduler.admin_book_appointment(909, 101, case.snapshot, slot)
    assert case.s.calendar.requests and not case.s.calendar.writes


@pytest.mark.asyncio
async def test_selected_day_uses_bounded_context_and_preserves_full_client_limit(admin_case, mocker):
    case = admin_case
    chosen = case.s.calendar.today + dt.timedelta(days=2)
    case.s.calendar.add_slot("chosen", days=2)
    case.s.calendar.add_slot("other", days=15)
    reads = mocker.spy(calendar, "get_booking_calendar_events")
    options = await case.scheduler.admin_booking_options(909, 101, expected_client=case.snapshot, selected_date=chosen)
    assert set(options["slots_by_date"]) == {chosen.isoformat()}
    assert [slot["event_id"] for slot in options["slots_by_date"][chosen.isoformat()]] == ["chosen"]
    reads.assert_awaited_once_with(chosen - dt.timedelta(days=1), chosen + dt.timedelta(days=1))
    assert options["client"] == case.snapshot and options["limit_reached"] is False

    for index in range(4):
        event = case.s.calendar.add_slot(f"booked-{index}", days=10 + index)
        case.s.calendar.events[event["id"]].update(summary="Клиент записан (Synthetic)",
            extendedProperties={"private": {"telegram_chat_id": "101"}})
    options = await case.scheduler.admin_booking_options(909, 101, selected_date=chosen)
    assert len(options["appointments"]) == 4 and options["limit_reached"]
    assert not options["slots_by_date"] and not case.s.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-1, 31])
async def test_selected_day_outside_horizon_rejects_before_calendar(admin_case, offset):
    from appointment_bot.admin_booking import AdminBookingRejected

    case = admin_case
    with pytest.raises(AdminBookingRejected):
        await case.scheduler.admin_booking_options(909, 101, selected_date=case.now[0].date() + dt.timedelta(days=offset))
    assert not case.s.calendar.requests


def test_one_local_state_reads_recurring_skips_only_once(admin_case):
    from sqlalchemy import event
    from appointment_bot.admin_booking import _local_state
    from appointment_bot.database_models import RecurringBookingSkip
    from test_admin_booking_service import _rule

    case = admin_case
    rule_id, day = _rule(case)
    with case.s.db.get_session() as session:
        session.add(RecurringBookingSkip(subscription_id=rule_id, target_date=day.isoformat()))
        session.commit()
    reads = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM recurring_booking_skips" in statement:
            reads.append(statement)

    event.listen(case.s.db.engine, "before_cursor_execute", record)
    try:
        _, _, skips = _local_state(case.s.db, 909, 101)
    finally:
        event.remove(case.s.db.engine, "before_cursor_execute", record)
    assert skips == {(rule_id, day.isoformat())}
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_admin_options_reuse_busy_context_without_a_second_full_calendar_scan(admin_case, mocker):
    case = admin_case
    case.s.calendar.add_slot("free")
    redundant = mocker.patch.object(calendar, "get_free_slots_for_date_range", new=AsyncMock(return_value={}))
    reads = mocker.spy(calendar, "_list_events")
    options = await case.scheduler.admin_booking_options(909, 101, expected_client=case.snapshot)
    assert [slot["event_id"] for slots in options["slots_by_date"].values() for slot in slots] == ["free"]
    redundant.assert_not_awaited()
    assert reads.await_count == 2  # One owned-client read and one shared free/busy context.
    assert not case.s.calendar.writes

    case.s.calendar.events["free"]["summary"] = "Alter: Synthetic client"
    reads.reset_mock()
    assert not (await case.scheduler.admin_booking_options(909, 101))["slots_by_date"]
    assert reads.await_count == 2  # Fresh again, not a cached success from the previous menu.


@pytest.mark.parametrize("own_rule", [False, True])
def test_reservations_without_foreign_rules_do_not_parse_calendar(own_rule, mocker):
    day = dt.date(2030, 1, 7)
    first = DEFAULT_TIMEZONE.localize(dt.datetime.combine(day, dt.time(12)))
    pending = [(first, first + dt.timedelta(hours=1))]
    rules = [(SimpleNamespace(chat_id=101), None)] if own_rule else []
    parser = mocker.patch.object(admin_booking, "event_interval", side_effect=AssertionError("Unneeded parse"))
    actual = admin_booking._reserved_intervals(101, (rules, pending), set(), [{}], day, day)
    assert actual == pending and actual is not pending
    parser.assert_not_called()


def test_reservation_index_keeps_longest_end_and_safe_fallback(mocker):
    first_day = dt.date(2030, 1, 7)
    last_day = first_day + dt.timedelta(days=14)
    first = DEFAULT_TIMEZONE.localize(dt.datetime.combine(first_day, dt.time(12)))
    rule = SimpleNamespace(id=7, chat_id=202, day_of_week=first_day.weekday(), time="12:00")

    def event(start, hours, **extra):
        return {"start": {"dateTime": start.isoformat()},
                "end": {"dateTime": (start + dt.timedelta(hours=hours)).isoformat()}, **extra}

    events = [event(first, 1), event(first.astimezone(dt.timezone.utc), 2),
              event(first, 8, status="cancelled"), event(first, 0)]
    for offset in range(1, 7):
        events.append(event(first + dt.timedelta(days=offset), 1))
    parser = mocker.spy(admin_booking, "event_interval")
    actual = admin_booking._reserved_intervals(101, ([(rule, None)], []),
                                              {(7, (first_day + dt.timedelta(days=7)).isoformat())},
                                              events, first_day, last_day)
    missing = DEFAULT_TIMEZONE.localize(dt.datetime.combine(last_day, dt.time(12)))
    midnight = DEFAULT_TIMEZONE.localize(dt.datetime.combine(last_day + dt.timedelta(days=1), dt.time.min))
    assert actual == [(first, first + dt.timedelta(hours=2)), (missing, midnight)]
    assert parser.call_count == len(events) - 1  # Cancelled events are never durations.
