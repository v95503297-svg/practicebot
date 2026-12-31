"""Waitlist uses real SQLite/outbox/services and synthetic Calendar HTTP only."""

import asyncio
import datetime as dt
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import event as sqlalchemy_event

from appointment_bot import google_calendar_client as calendar_client
from appointment_bot.booking_presentation import booking_timezone_label
from appointment_bot.config import BOOKING_LEAD_TIME_HOURS, DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD
from appointment_bot.database import Database
from appointment_bot.database_models import (
    BlockedUser, Client, NotificationOutbox, PendingReschedule, PendingRecurringOperation, RecurringBooking, RecurringBookingSkip,
    WaitlistOffer, WaitlistSubscription,
)
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.notifications import NotificationService
from appointment_bot.recurrence import rule_snapshot
from appointment_bot.waitlist import ALERT_INTERVAL_SECONDS, WAITLIST_TTL_SECONDS, WaitlistService


@pytest_asyncio.fixture
async def waiting(booking_scenario):
    scenario = booking_scenario
    now = [int(dt.datetime.now(DEFAULT_TIMEZONE).timestamp())]
    notifications = NotificationService(scenario.db, clock=lambda: now[0])
    service = WaitlistService(scenario.db, scenario.booking, notifications, clock=lambda: now[0])
    notifications.register_validator("waitlist", service.validate_offer)
    yield SimpleNamespace(scenario=scenario, service=service, notifications=notifications, now=now)
    assert scenario.calendar.writes == []
    assert all(method == "GET" for method, _, _ in scenario.calendar.requests)


def outbox_rows(db):
    with db.get_session() as session:
        return [{column.name: getattr(row, column.name) for column in NotificationOutbox.__table__.columns}
                for row in session.query(NotificationOutbox).order_by(NotificationOutbox.key)]


async def offered(case):
    event = case.scenario.calendar.add_slot("available")
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    subscription = case.service.subscribe(101, [start.weekday()], 12 * 60, 14 * 60)
    assert (await case.service.scan())["enqueued"] == 1
    return subscription, event, outbox_rows(case.scenario.db)[0]


@pytest.mark.asyncio
async def test_waitlist_is_explicit_and_empty_scan_has_no_calendar_requests(waiting):
    assert waiting.service.get(101) is None
    assert await waiting.service.scan() == {"checked": 0, "enqueued": 0}
    assert waiting.scenario.calendar.requests == []
    subscription = waiting.service.subscribe(101, [4, 0, 4], 9 * 60, 18 * 60)
    assert subscription["weekdays"] == (0, 4)
    assert len(subscription["generation"]) == 32
    assert subscription["expires_at"] == waiting.now[0] + WAITLIST_TTL_SECONDS
    assert waiting.service.get(101) == subscription


@pytest.mark.asyncio
@pytest.mark.parametrize("weekdays,start,end", [([], 0, 1440), ([7], 0, 1440), ([True], 0, 1440),
                                              ([0], 600, 600), ([0], -1, 600), ([0], 0, 1441)])
async def test_invalid_preferences_cannot_create_subscription(waiting, weekdays, start, end):
    with pytest.raises(ValueError):
        waiting.service.subscribe(101, weekdays, start, end)
    assert waiting.service.get(101) is None


@pytest.mark.asyncio
async def test_scan_uses_two_batch_reads_for_clients_and_delivery_rechecks_fresh_event(waiting):
    scenario = waiting.scenario
    event = scenario.calendar.add_slot("available")
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    for chat_id in (101, 202):
        waiting.service.subscribe(chat_id, [start.weekday()], 12 * 60, 13 * 60)
    assert await waiting.service.scan() == {"checked": 2, "enqueued": 2}
    assert len(scenario.calendar.requests) == 2
    assert all(event_id is None for _, event_id, _ in scenario.calendar.requests)
    assert not scenario.bot.send_message.await_count
    result = await waiting.notifications.deliver(scenario.bot)
    assert result["sent"] == 2
    assert any(event_id == "available" for _, event_id, _ in scenario.calendar.requests)
    for call in scenario.bot.send_message.await_args_list:
        assert "12:00–13:00" in call.kwargs["text"]
        assert booking_timezone_label() in call.kwargs["text"]
        assert call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "waitlist:book"


@pytest.mark.asyncio
async def test_scan_bounds_constraint_queries_for_one_hundred_candidates(waiting):
    scenario = waiting.scenario
    slot = scenario.calendar.add_slot("available-to-one-hundred")
    first_day = dt.datetime.fromisoformat(slot["start"]["dateTime"]).date()
    with scenario.db.get_session() as session:
        for chat_id in range(1000, 1100):
            session.add(Client(chat_id=chat_id, name=f"Synthetic waitlist client {chat_id}"))
            rule = RecurringBooking(chat_id=chat_id, day_of_week=first_day.weekday(), time="18:00")
            session.add(rule)
            session.flush()
            for day in (first_day - dt.timedelta(days=365), first_day, first_day + dt.timedelta(days=365)):
                session.add(RecurringBookingSkip(subscription_id=rule.id, target_date=day.isoformat()))
        session.commit()
    for chat_id in range(1000, 1100):
        waiting.service.subscribe(chat_id, range(7), 0, 1440)
    statements = []

    def count_selects(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    sqlalchemy_event.listen(scenario.db.engine, "before_cursor_execute", count_selects)
    try:
        assert await waiting.service.scan() == {"checked": 100, "enqueued": 100}
    finally:
        sqlalchemy_event.remove(scenario.db.engine, "before_cursor_execute", count_selects)
    constraint_reads = sum("FROM recurring_bookings LEFT OUTER JOIN recurring_pauses" in item for item in statements)
    assert len(scenario.calendar.requests) == 2
    # Measured on this same fixture before batching: 1313 SELECTs, including
    # 102 complete rule/pause snapshots. Keep a budget, not an exact ORM count.
    assert len(statements) <= 550
    assert constraint_reads == 2


@pytest.mark.asyncio
async def test_constraint_skips_are_limited_to_inclusive_scan_horizon(waiting):
    today = waiting.scenario.calendar.today
    last_day = today + dt.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)
    with waiting.scenario.db.get_session() as session:
        rule = RecurringBooking(chat_id=202, day_of_week=today.weekday(), time="12:00")
        session.add(rule)
        session.flush()
        for day in (today - dt.timedelta(days=1), today, last_day, last_day + dt.timedelta(days=1)):
            session.add(RecurringBookingSkip(subscription_id=rule.id, target_date=day.isoformat()))
        session.commit()
    with waiting.scenario.db.get_session() as session:
        constraints = waiting.service._constraints(session, first_day=today, last_day=last_day)
        assert constraints[0][0][0].skipped_dates == {today.isoformat(), last_day.isoformat()}
        same_day = waiting.service._constraints(session, first_day=last_day, last_day=last_day)
        assert same_day[0][0][0].skipped_dates == {last_day.isoformat()}


@pytest.mark.asyncio
@pytest.mark.parametrize("change,recipients", [
    ("rule", set()), ("skip-removed", set()), ("skip-added", {101}),
    ("blocked", {202}), ("disabled", {202}), ("new-generation", {202}),
    ("deleted-profile", {202}), ("pending-transfer", {202}), ("pending-recurring", {202}),
])
async def test_scan_refreshes_constraints_and_profiles_after_last_await(waiting, monkeypatch, change, recipients):
    scenario = waiting.scenario
    event = scenario.calendar.add_slot("available")
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    for chat_id in (101, 202):
        waiting.service.subscribe(chat_id, range(7), 0, 1440)
    if change in {"skip-removed", "skip-added"}:
        with scenario.db.get_session() as session:
            rule = RecurringBooking(chat_id=202, day_of_week=start.weekday(), time="12:00")
            session.add(rule)
            session.flush()
            rule_id = rule.id
            if change == "skip-removed":
                session.add(RecurringBookingSkip(subscription_id=rule_id, target_date=start.date().isoformat()))
            session.commit()
    original_check = scenario.booking.check_booking_limit
    calls = []

    async def changed_during_last_await(chat_id, *, active_appointments=None):
        calls.append(chat_id)
        at_limit = await original_check(chat_id, active_appointments=active_appointments)
        if chat_id == 202:
            await asyncio.sleep(0)
            # Earlier client's state changes during the final client's await.
            # This real commit also rejects holding the batch writer lock over IO.
            if change == "disabled":
                waiting.service.disable(101)
            elif change == "new-generation":
                waiting.service.subscribe(101, range(7), 0, 1440)
            else:
                with scenario.db.get_session() as session:
                    if change == "rule":
                        session.add(RecurringBooking(chat_id=202, day_of_week=start.weekday(), time="12:00"))
                    elif change == "skip-removed":
                        session.delete(session.get(RecurringBookingSkip, (rule_id, start.date().isoformat())))
                    elif change == "skip-added":
                        session.add(RecurringBookingSkip(subscription_id=rule_id, target_date=start.date().isoformat()))
                    elif change == "blocked":
                        session.add(BlockedUser(chat_id=101, blocked_by=1001))
                    elif change == "deleted-profile":
                        session.delete(session.get(Client, 101))
                    elif change == "pending-transfer":
                        later = deepcopy(event)
                        for edge in ("start", "end"):
                            value = dt.datetime.fromisoformat(later[edge]["dateTime"]) + dt.timedelta(days=10)
                            later[edge]["dateTime"] = value.isoformat()
                        session.add(PendingReschedule(chat_id=101, payload=json.dumps({"source": later, "free_target": later})))
                    elif change == "pending-recurring":
                        session.add(PendingRecurringOperation(
                            chat_id=101, kind="cancellation", payload=json.dumps({"reserved_intervals": []}),
                        ))
                    session.commit()
        return at_limit

    monkeypatch.setattr(scenario.booking, "check_booking_limit", changed_during_last_await)
    assert await waiting.service.scan() == {"checked": 2, "enqueued": len(recipients)}
    assert calls == [101, 202]
    assert {row["recipient_id"] for row in outbox_rows(scenario.db)} == recipients


@pytest.mark.asyncio
async def test_overlapping_scanners_keep_one_offer_and_hourly_allowance_per_client(waiting):
    scenario = waiting.scenario
    scenario.calendar.add_slot("available")
    for chat_id in (101, 202):
        waiting.service.subscribe(chat_id, range(7), 0, 1440)
    other = WaitlistService(scenario.db, scenario.booking, waiting.notifications, clock=lambda: waiting.now[0])
    scans = await asyncio.gather(waiting.service.scan(), other.scan())
    assert sum(result["enqueued"] for result in scans) == 2
    assert {row["recipient_id"] for row in outbox_rows(scenario.db)} == {101, 202}
    with scenario.db.get_session() as session:
        assert session.query(WaitlistOffer).count() == 2
        assert all(session.get(WaitlistSubscription, chat_id).last_alert_at == waiting.now[0] for chat_id in (101, 202))


@pytest.mark.asyncio
async def test_batch_snapshot_is_protected_from_other_writer_but_not_reused_for_delivery(waiting, monkeypatch):
    scenario = waiting.scenario
    event = scenario.calendar.add_slot("available")
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    waiting.service.subscribe(101, range(7), 0, 1440)
    with scenario.db.get_session() as session:
        session.add(RecurringBooking(chat_id=202, day_of_week=start.weekday(), time="18:00"))
        session.commit()
    original_enqueue = waiting.notifications.enqueue
    blocked_writes = []

    def concurrent_rule_change(*args, **kwargs):
        # A different SQLite connection must not invalidate the shared snapshot
        # between the final constraints read and this outbox insertion.
        with closing(sqlite3.connect(scenario.db.engine.url.database, timeout=0)) as other:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("UPDATE recurring_bookings SET time = ? WHERE chat_id = ?", ("12:00", 202))
            blocked_writes.append(True)
        return original_enqueue(*args, **kwargs)

    monkeypatch.setattr(waiting.notifications, "enqueue", concurrent_rule_change)
    assert await waiting.service.scan() == {"checked": 1, "enqueued": 1}
    assert blocked_writes == [True]
    # Once the bounded transaction ends, later changes are allowed and the
    # separate delivery validation must observe them instead of the snapshot.
    with scenario.db.get_session() as session:
        session.query(RecurringBooking).filter_by(chat_id=202).one().time = "12:00"
        session.commit()
    assert (await waiting.notifications.deliver(scenario.bot))["suppressed"] == 1
    scenario.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("occupied", [False, True])
async def test_offer_and_delivery_validation_survive_reopening_database(waiting, occupied):
    subscription, _, row = await offered(waiting)
    waiting.scenario.db.engine.dispose()
    reopened = Database(str(waiting.scenario.db.engine.url))
    try:
        notifications = NotificationService(reopened, clock=lambda: waiting.now[0])
        service = WaitlistService(reopened, waiting.scenario.booking, notifications, clock=lambda: waiting.now[0])
        notifications.register_validator("waitlist", service.validate_offer)
        assert service.get(101)["generation"] == subscription["generation"]
        with reopened.get_session() as session:
            assert session.get(WaitlistOffer, row["key"]).event_id == "available"
        if occupied:
            event = waiting.scenario.calendar.events["available"]
            event["summary"] = "Клиент записан (Synthetic Two)"
            event["extendedProperties"]["private"]["telegram_chat_id"] = "202"
        result = await notifications.deliver(waiting.scenario.bot)
        assert result["suppressed" if occupied else "sent"] == 1
        assert waiting.scenario.bot.send_message.await_count == int(not occupied)
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_hourly_limit_dedupe_ignores_etag_and_survives_service_restart(waiting):
    _, _, row = await offered(waiting)
    waiting.scenario.calendar.add_slot("later", hour=13)
    await waiting.notifications.deliver(waiting.scenario.bot)
    waiting.now[0] += ALERT_INTERVAL_SECONDS - 1
    assert (await waiting.service.scan())["enqueued"] == 0
    waiting.now[0] += 1
    waiting.scenario.calendar.events["available"]["etag"] = '"new-sibling-version"'
    # The same instant encoded in UTC must also keep its dedupe identity.
    for edge in ("start", "end"):
        value = dt.datetime.fromisoformat(waiting.scenario.calendar.events["available"][edge]["dateTime"])
        waiting.scenario.calendar.events["available"][edge]["dateTime"] = value.astimezone(dt.timezone.utc).isoformat()
    restored = WaitlistService(waiting.scenario.db, waiting.scenario.booking, waiting.notifications,
                               clock=lambda: waiting.now[0])
    assert (await restored.scan())["enqueued"] == 1
    with waiting.scenario.db.get_session() as session:
        offers = session.query(WaitlistOffer).all()
        assert {offer.event_id for offer in offers} == {"available", "later"}
        assert session.get(WaitlistOffer, row["key"]) is not None


@pytest.mark.asyncio
async def test_pending_offer_prevents_accumulating_more_notifications(waiting):
    await offered(waiting)
    waiting.scenario.calendar.add_slot("later", hour=13)
    waiting.now[0] += ALERT_INTERVAL_SECONDS
    assert (await waiting.service.scan())["enqueued"] == 0
    assert len(outbox_rows(waiting.scenario.db)) == 1


@pytest.mark.asyncio
async def test_whole_session_must_fit_selected_day_and_time_window(waiting):
    first = waiting.scenario.calendar.add_slot("outside-window", hour=11, minute=30)
    waiting.scenario.calendar.add_slot("fits", hour=12)
    waiting.scenario.calendar.add_slot("wrong-day", days=3, hour=12)
    weekday = dt.datetime.fromisoformat(first["start"]["dateTime"]).weekday()
    waiting.service.subscribe(101, [weekday], 11 * 60, 12 * 60)
    assert (await waiting.service.scan())["enqueued"] == 0
    waiting.service.subscribe(101, [weekday], 12 * 60, 13 * 60)
    assert (await waiting.service.scan())["enqueued"] == 1
    with waiting.scenario.db.get_session() as session:
        assert session.query(WaitlistOffer).one().event_id == "fits"


@pytest.mark.asyncio
@pytest.mark.parametrize("exclusion", ["recurring", "pending-source", "pending-target", "malformed-pending"])
async def test_scan_conservatively_excludes_regular_rules_and_pending_intervals(waiting, exclusion):
    event = waiting.scenario.calendar.add_slot("excluded")
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    waiting.service.subscribe(101, [start.weekday()], 0, 1440)
    with waiting.scenario.db.get_session() as session:
        if exclusion == "recurring":
            session.add(RecurringBooking(chat_id=202, day_of_week=start.weekday(), time="12:00"))
        elif exclusion == "malformed-pending":
            session.add(PendingReschedule(chat_id=202, payload='{"source": null}'))
        else:
            other = waiting.scenario.calendar.add_slot("other", days=5)
            payload = {"source": event if exclusion == "pending-source" else other,
                       "free_target": event if exclusion == "pending-target" else other}
            session.add(PendingReschedule(chat_id=202, payload=json.dumps(payload)))
        session.commit()
    assert (await waiting.service.scan())["enqueued"] == 0


def recurring_occurrence(scenario, cadence="weekly", *, skipped=True):
    """Seed a rule and the Calendar state after one deliberately skipped date."""
    first = scenario.calendar.today + dt.timedelta(days=2)
    twice = cadence == "twice-weekly"
    target = scenario.calendar.add_slot("cancelled-occurrence", days=5 if twice else 2, hour=15 if twice else 12)
    target_date = dt.datetime.fromisoformat(target["start"]["dateTime"]).date()
    with scenario.db.get_session() as session:
        rule = RecurringBooking(
            chat_id=202, day_of_week=first.weekday(), time="12:00", anchor_date=first.isoformat(),
            interval_weeks=2 if cadence == "fortnightly" else 1,
            second_day_of_week=(first + dt.timedelta(days=3)).weekday() if twice else None,
            second_time="15:00" if twice else None,
        )
        session.add(rule)
        session.flush()
        identity = rule_snapshot(rule)
        if skipped:
            session.add(RecurringBookingSkip(subscription_id=rule.id, target_date=target_date.isoformat()))
        session.commit()
    return target, identity


@pytest.mark.asyncio
@pytest.mark.parametrize("cadence", ["weekly", "twice-weekly", "fortnightly"])
async def test_real_recurring_cancellation_offers_only_released_date_to_other_client(booking_scenario, cadence):
    scenario = booking_scenario
    event, identity = recurring_occurrence(scenario, cadence, skipped=False)
    assert await scenario.booking.book_appointment(
        202, "Scenario Client Two", None, scenario.calendar.slot(event), recurring_subscription_id=identity[0],
    )
    assert await scenario.recurring.cancel_appointment(
        event["id"], 202, expected_etag=scenario.calendar.events[event["id"]]["etag"],
    )
    released = scenario.calendar.events[event["id"]]
    assert released["summary"] == scenario.calendar.free_summary
    assert not released.get("extendedProperties", {}).get("private", {}).get("telegram_chat_id")
    target_start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    with scenario.db.get_session() as session:
        assert rule_snapshot(session.get(RecurringBooking, identity[0])) == identity
        assert session.get(RecurringBookingSkip, (identity[0], target_start.date().isoformat())) is not None

    # Published neighbouring regular slots must not leak into these offers.
    target_days = (target_start.date() - scenario.calendar.today).days
    scenario.calendar.add_slot(
        "next-occurrence", days=target_days + (14 if cadence == "fortnightly" else 7), hour=target_start.hour,
    )
    if cadence == "twice-weekly":
        scenario.calendar.add_slot("other-weekday", days=2)
    writes_before_waitlist = deepcopy(scenario.calendar.writes)
    notifications = NotificationService(scenario.db)
    service = WaitlistService(scenario.db, scenario.booking, notifications)
    notifications.register_validator("waitlist", service.validate_offer)
    for chat_id in (101, 202):
        service.subscribe(chat_id, range(7), 0, 1440)

    assert await service.scan() == {"checked": 2, "enqueued": 1}
    with scenario.db.get_session() as session:
        offer = session.query(WaitlistOffer).one()
        assert (offer.chat_id, offer.event_id) == (101, event["id"])
    assert (await notifications.deliver(scenario.bot))["sent"] == 1
    assert [call.kwargs["chat_id"] for call in scenario.bot.send_message.await_args_list] == [101]
    assert (await service.scan())["enqueued"] == 0
    assert scenario.calendar.writes == writes_before_waitlist


@pytest.mark.asyncio
@pytest.mark.parametrize("cadence", ["weekly", "twice-weekly", "fortnightly"])
async def test_recurring_skip_preserves_neighbouring_dates_and_cadence(waiting, cadence):
    event, _ = recurring_occurrence(waiting.scenario, cadence)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    interval = (start, start + dt.timedelta(hours=1))
    with waiting.scenario.db.get_session() as session:
        constraints = waiting.service._constraints(session)
    assert not waiting.service._excluded(interval, constraints, 101)
    assert waiting.service._excluded(interval, constraints, 202)
    next_start = start + dt.timedelta(days=14 if cadence == "fortnightly" else 7)
    assert waiting.service._excluded((next_start, next_start + dt.timedelta(hours=1)), constraints, 101)
    if cadence == "fortnightly":
        off_week = start + dt.timedelta(days=7)
        assert not waiting.service._excluded((off_week, off_week + dt.timedelta(hours=1)), constraints, 101)
    elif cadence == "twice-weekly":
        other_day = start - dt.timedelta(days=3, hours=3)
        assert waiting.service._excluded((other_day, other_day + dt.timedelta(hours=1)), constraints, 101)


@pytest.mark.asyncio
@pytest.mark.parametrize("second_owner_skipped", [False, True])
async def test_recurring_skip_does_not_release_another_owners_rule(waiting, second_owner_skipped):
    event, _ = recurring_occurrence(waiting.scenario)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    with waiting.scenario.db.get_session() as session:
        session.add(Client(chat_id=303, name="Scenario Client Three"))
        rule = RecurringBooking(chat_id=303, day_of_week=start.weekday(), time="12:00")
        session.add(rule)
        session.flush()
        if second_owner_skipped:
            session.add(RecurringBookingSkip(subscription_id=rule.id, target_date=start.date().isoformat()))
        session.commit()
    waiting.service.subscribe(101, range(7), 0, 1440)
    assert (await waiting.service.scan())["enqueued"] == int(second_owner_skipped)
    if second_owner_skipped:
        assert (await waiting.notifications.deliver(waiting.scenario.bot))["sent"] == 1
    else:
        assert outbox_rows(waiting.scenario.db) == []
        waiting.scenario.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_recurring_skip_added_during_scan_calendar_read_is_seen(waiting, monkeypatch):
    event, identity = recurring_occurrence(waiting.scenario, skipped=False)
    day = dt.datetime.fromisoformat(event["start"]["dateTime"]).date().isoformat()
    waiting.service.subscribe(101, range(7), 0, 1440)
    changed = False

    async def cancellation_during_read(request):
        nonlocal changed
        response = await waiting.scenario.calendar.handle(request)
        if not changed:
            changed = True
            with waiting.scenario.db.get_session() as session:
                session.add(RecurringBookingSkip(subscription_id=identity[0], target_date=day))
                session.commit()
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(cancellation_during_read)) as client:
        monkeypatch.setattr(calendar_client, "get_http_client", lambda: client)
        assert (await waiting.service.scan())["enqueued"] == 1
    assert changed


@pytest.mark.asyncio
@pytest.mark.parametrize("change,timing", [
    (None, "before"), ("removed-skip", "before"), ("removed-skip", "during-calendar"),
    ("another-owner", "before"), ("another-owner", "during-calendar"),
])
async def test_skipped_occurrence_offer_rechecks_rules_after_restart_and_calendar(waiting, monkeypatch, change, timing):
    event, identity = recurring_occurrence(waiting.scenario)
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    waiting.service.subscribe(101, range(7), 0, 1440)
    assert (await waiting.service.scan())["enqueued"] == 1
    waiting.scenario.db.engine.dispose()
    reopened = Database(str(waiting.scenario.db.engine.url))
    changed = False

    def reserve_again():
        nonlocal changed
        changed = True
        with reopened.get_session() as session:
            if change == "removed-skip":
                session.delete(session.get(RecurringBookingSkip, (identity[0], start.date().isoformat())))
            elif change == "another-owner":
                session.add(Client(chat_id=303, name="Scenario Client Three"))
                session.add(RecurringBooking(chat_id=303, day_of_week=start.weekday(), time="12:00"))
            session.commit()

    async def reservation_during_read(request):
        response = await waiting.scenario.calendar.handle(request)
        if timing == "during-calendar" and not changed and request.url.path.endswith("/" + event["id"]):
            reserve_again()
        return response

    try:
        notifications = NotificationService(reopened, clock=lambda: waiting.now[0])
        service = WaitlistService(reopened, waiting.scenario.booking, notifications, clock=lambda: waiting.now[0])
        notifications.register_validator("waitlist", service.validate_offer)
        if change and timing == "before":
            reserve_again()
        async with httpx.AsyncClient(transport=httpx.MockTransport(reservation_during_read)) as client:
            monkeypatch.setattr(calendar_client, "get_http_client", lambda: client)
            result = await notifications.deliver(waiting.scenario.bot)
        assert result["suppressed" if change else "sent"] == 1
        assert waiting.scenario.bot.send_message.await_count == int(change is None)
        assert changed is bool(change)
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["off", "changed-preferences", "expired", "blocked", "deleted-profile",
                                  "cancelled-event", "missing-event", "occupied", "free-with-owner",
                                  "changed-interval", "lead-time", "new-rule", "new-transfer", "booking-limit"])
async def test_stale_offer_is_suppressed_without_telegram_send(waiting, change):
    subscription, event, _ = await offered(waiting)
    db = waiting.scenario.db
    if change == "off":
        assert waiting.service.disable(101, subscription["generation"])
    elif change == "changed-preferences":
        waiting.service.subscribe(101, range(7), 0, 60)
    elif change == "expired":
        waiting.now[0] += WAITLIST_TTL_SECONDS
    elif change in {"blocked", "deleted-profile", "new-rule", "new-transfer"}:
        with db.get_session() as session:
            if change == "blocked":
                session.add(BlockedUser(chat_id=101, blocked_by=1001))
            elif change == "deleted-profile":
                session.delete(session.get(Client, 101))
            elif change == "new-rule":
                session.add(RecurringBooking(chat_id=202, day_of_week=subscription["weekdays"][0], time="12:00"))
            else:
                session.add(PendingReschedule(chat_id=202, payload=json.dumps({"source": event, "free_target": event})))
            session.commit()
    elif change == "cancelled-event":
        waiting.scenario.calendar.events["available"]["status"] = "cancelled"
    elif change == "missing-event":
        del waiting.scenario.calendar.events["available"]
    elif change in {"occupied", "free-with-owner"}:
        waiting.scenario.calendar.events["available"]["extendedProperties"]["private"]["telegram_chat_id"] = "202"
        if change == "occupied":
            waiting.scenario.calendar.events["available"]["summary"] = "Клиент записан (Synthetic Two)"
    elif change == "changed-interval":
        for edge in ("start", "end"):
            value = dt.datetime.fromisoformat(event[edge]["dateTime"]) + dt.timedelta(minutes=30)
            waiting.scenario.calendar.events["available"][edge]["dateTime"] = value.isoformat()
    elif change == "lead-time":
        waiting.now[0] = int(dt.datetime.fromisoformat(event["start"]["dateTime"]).timestamp()) - BOOKING_LEAD_TIME_HOURS * 3600 + 1
    elif change == "booking-limit":
        for index in range(4):
            occupied = waiting.scenario.calendar.add_slot(f"owned-{index}", days=4 + index)
            occupied["summary"] = "Клиент записан (Synthetic One)"
            occupied["extendedProperties"]["private"]["telegram_chat_id"] = "101"
            waiting.scenario.calendar.events[occupied["id"]] = occupied
    await waiting.notifications.deliver(waiting.scenario.bot)
    waiting.scenario.bot.send_message.assert_not_awaited()
    assert outbox_rows(db)[0]["status"] == "suppressed"


@pytest.mark.asyncio
async def test_disable_and_preference_change_scrub_bodies_preserve_sent_fact_and_stale_generation(waiting):
    previous, _, sent = await offered(waiting)
    await waiting.notifications.deliver(waiting.scenario.bot)
    current = waiting.service.subscribe(101, range(7), 0, 1440)
    assert current["generation"] != previous["generation"]
    assert not waiting.service.disable(101, previous["generation"])
    assert waiting.service.get(101)["generation"] == current["generation"]
    row = next(row for row in outbox_rows(waiting.scenario.db) if row["key"] == sent["key"])
    assert (row["status"], row["text"], row["markup_json"]) == ("sent", "", None)
    with waiting.scenario.db.get_session() as session:
        assert session.query(WaitlistOffer).count() == 0
    assert (await waiting.service.scan())["enqueued"] == 1
    assert waiting.service.disable(101, current["generation"])
    assert waiting.service.get(101) is None
    assert {row["status"] for row in outbox_rows(waiting.scenario.db)} == {"sent", "suppressed"}


@pytest.mark.asyncio
async def test_expiry_cleans_typed_offers_and_pending_private_payload(waiting):
    await offered(waiting)
    waiting.now[0] += WAITLIST_TTL_SECONDS
    assert waiting.service.get(101) is None
    assert (await waiting.service.scan())["enqueued"] == 0
    with waiting.scenario.db.get_session() as session:
        assert session.query(WaitlistOffer).count() == 0
        assert session.query(WaitlistSubscription).count() == 0
    assert outbox_rows(waiting.scenario.db)[0]["text"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_offer", [1, 2])
async def test_enqueue_failure_rolls_back_offer_and_hourly_allowance(waiting, monkeypatch, failing_offer):
    event = waiting.scenario.calendar.add_slot("available")
    start = dt.datetime.fromisoformat(event["start"]["dateTime"])
    for chat_id in (101, 202):
        waiting.service.subscribe(chat_id, [start.weekday()], 0, 1440)
    original_enqueue = waiting.notifications.enqueue
    calls = 0

    def unavailable(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == failing_offer:
            raise RuntimeError("synthetic queue failure")
        return original_enqueue(*args, **kwargs)

    monkeypatch.setattr(waiting.notifications, "enqueue", unavailable)
    with pytest.raises(RuntimeError, match="synthetic queue failure"):
        await waiting.service.scan()
    for chat_id in (101, 202):
        assert waiting.service.get(chat_id)["last_alert_at"] is None
    with waiting.scenario.db.get_session() as session:
        assert session.query(WaitlistOffer).count() == 0
        assert session.query(NotificationOutbox).count() == 0


@pytest.mark.asyncio
async def test_calendar_failure_does_not_send_stale_offer_and_retries_via_outbox(waiting, monkeypatch):
    await offered(waiting)

    def unavailable(request):
        return httpx.Response(403, json={"error": {"message": "synthetic unavailable"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(calendar_client, "get_http_client", lambda: client)
            result = await waiting.notifications.deliver(waiting.scenario.bot)
    assert result["retry"] == 1
    waiting.scenario.bot.send_message.assert_not_awaited()
    waiting.now[0] += 30
    assert (await waiting.notifications.deliver(waiting.scenario.bot))["sent"] == 1


@pytest.mark.asyncio
async def test_scan_calendar_failure_does_not_create_offer(waiting, monkeypatch):
    waiting.service.subscribe(101, range(7), 0, 1440)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(403))) as client:
        monkeypatch.setattr(calendar_client, "get_http_client", lambda: client)
        with pytest.raises(calendar_client.CalendarServiceError):
            await waiting.service.scan()
    assert outbox_rows(waiting.scenario.db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["blocked", "disabled"])
async def test_local_state_is_rechecked_after_calendar_await(waiting, monkeypatch, change):
    await offered(waiting)

    async def blocked_during_read(request):
        response = await waiting.scenario.calendar.handle(request)
        if request.url.path.endswith("/available"):
            if change == "disabled":
                waiting.service.disable(101)
            else:
                with waiting.scenario.db.get_session() as session:
                    session.add(BlockedUser(chat_id=101, blocked_by=1001))
                    session.commit()
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(blocked_during_read)) as client:
        monkeypatch.setattr(calendar_client, "get_http_client", lambda: client)
        assert (await waiting.notifications.deliver(waiting.scenario.bot))["suppressed"] == 1
    waiting.scenario.bot.send_message.assert_not_awaited()


def test_migration_preserves_outbox_and_refuses_active_or_pending_waitlist_downgrade(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'migration.sqlite3').as_posix()}")
    try:
        upgrade_database(db.engine, "0006_notification_outbox")
        # Use the fields present in these historical schemas, not the current
        # Client ORM or services that read newer profile/archive columns.
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO clients (chat_id,name) VALUES (?,?)", (101, "Synthetic existing client"),
            )
            connection.exec_driver_sql(
                "INSERT INTO notification_outbox "
                "(key,recipient_id,recipient_is_client,kind,text,status,attempts,due_at,created_at,updated_at) "
                "VALUES ('booking:keep',101,1,'booking','Existing confirmation','pending',0,2000000000,2000000000,2000000000)"
            )
            original = connection.exec_driver_sql("SELECT * FROM notification_outbox").all()
        # Test this feature's downgrade guard independently of later migrations.
        upgrade_database(db.engine, "0011_therapist_workspace")
        generation = "a" * 32
        expires_at = int(dt.datetime.now(dt.timezone.utc).timestamp()) + WAITLIST_TTL_SECONDS
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO waitlist_subscriptions "
                "(chat_id,generation,weekdays_mask,start_minute,end_minute,expires_at,last_alert_at) "
                "VALUES (101,?,1,0,1440,?,NULL)", (generation, expires_at),
            )
        assert current_revision(db.engine) == "0011_therapist_workspace"
        with db.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT * FROM notification_outbox").all() == original
        with db.engine.connect() as connection:
            with pytest.raises(RuntimeError, match="Disable active waitlists"):
                command.downgrade(_make_config(connection), "0006_notification_outbox")
        assert current_revision(db.engine) == "0007_waitlist"
        with db.engine.begin() as connection:
            # The active preference was not dropped by the refused downgrade.
            assert connection.exec_driver_sql(
                "SELECT generation,expires_at FROM waitlist_subscriptions WHERE chat_id=101"
            ).one() == (generation, expires_at)
            assert connection.exec_driver_sql(
                "DELETE FROM waitlist_subscriptions WHERE chat_id=101 AND generation=?", (generation,),
            ).rowcount == 1
            connection.exec_driver_sql(
                "INSERT INTO notification_outbox "
                "(key,recipient_id,recipient_is_client,kind,text,status,attempts,due_at,created_at,updated_at) "
                "VALUES ('waitlist:pending',101,1,'waitlist','Undelivered offer','pending',0,2000000000,2000000000,2000000000)"
            )
        with db.engine.connect() as connection:
            with pytest.raises(RuntimeError, match="Disable active waitlists"):
                command.downgrade(_make_config(connection), "0006_notification_outbox")
        assert current_revision(db.engine) == "0007_waitlist"
        with db.engine.begin() as connection:
            assert connection.exec_driver_sql(
                "UPDATE notification_outbox SET status='sent',updated_at=2000000001,error_category=NULL "
                "WHERE key='waitlist:pending' AND status='pending'"
            ).rowcount == 1
            before_downgrade = connection.exec_driver_sql("SELECT * FROM notification_outbox ORDER BY key").all()
        with db.engine.connect() as connection:
            command.downgrade(_make_config(connection), "0006_notification_outbox")
        assert current_revision(db.engine) == "0006_notification_outbox"
        with db.engine.connect() as connection:
            rows = connection.exec_driver_sql("SELECT * FROM notification_outbox ORDER BY key").all()
            assert len(rows) == 2 and rows == before_downgrade
            assert connection.exec_driver_sql("SELECT name FROM clients WHERE chat_id=101").scalar_one() == "Synthetic existing client"
    finally:
        db.engine.dispose()
