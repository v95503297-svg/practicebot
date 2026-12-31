"""Admin bookings exercise real SQLite and offline Calendar, never live clients."""

import asyncio
import datetime as dt
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from telegram.error import TimedOut

from appointment_bot import admin_booking, google_calendar_services as calendar
from appointment_bot.admin_booking import AdminBookingRejected
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import (
    BlockedUser, Client, NotificationOutbox, PendingReschedule, RecurringBooking, RecurringBookingSkip, RecurringPause,
)
from appointment_bot.notifications import NotificationService
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingLimitReachedError, BookingService


@pytest_asyncio.fixture
async def admin_case(booking_scenario, monkeypatch):
    s = booking_scenario
    monkeypatch.setattr(settings, "ADMIN_IDS", [909])
    now = [dt.datetime.now(s.calendar.timezone)]
    monkeypatch.setattr(admin_booking, "_now", lambda: now[0])
    notifications = NotificationService(s.db)
    booking = BookingService(notifications)
    scheduler = SchedulerService(s.db, booking, notifications=notifications)
    with s.db.get_session() as session:
        client = session.get(Client, 101)
        snapshot = {name: getattr(client, name) for name in ("chat_id", "name", "telegram_contact", "reminder_hours")}
    return SimpleNamespace(s=s, now=now, notifications=notifications, booking=booking, scheduler=scheduler, snapshot=snapshot)


def _seed_owned(case, event_id, *, owner=101, days=2, hour=12):
    s = case.s
    s.calendar.add_slot(event_id, days=days, hour=hour)
    event = s.calendar.events[event_id]
    event["summary"] = "Клиент записан (Synthetic Client)"
    event["extendedProperties"]["private"] = {"telegram_chat_id": str(owner), "booking_origin": "manual"}
    return event


def _rule(case, *, owner=202, days=2, time="12:00", interval=1, second=None):
    date = case.s.calendar.today + dt.timedelta(days=days)
    with case.s.db.get_session() as session:
        rule = RecurringBooking(chat_id=owner, day_of_week=date.weekday(), time=time,
                                interval_weeks=interval, anchor_date=date.isoformat(),
                                second_day_of_week=second, second_time="12:00" if second is not None else None)
        session.add(rule)
        session.commit()
        return rule.id, date


def _notice(db, key):
    with db.get_session() as session:
        row = session.get(NotificationOutbox, key)
        return SimpleNamespace(text=row.text, recipient_id=row.recipient_id, subject_id=row.subject_id, status=row.status)


def _slot_ids(options):
    return {slot["event_id"] for slots in options["slots_by_date"].values() for slot in slots}


def _regular(case, frequency, previous=()):
    from appointment_bot.meeting_history import ensure_profile
    with case.s.db.get_session() as session, session.begin():
        generation = ensure_profile(session, 101).generation
    return admin_booking.RegularSelection(frequency, generation, previous)


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency", ["weekly", "twice", "fortnightly"])
async def test_admin_creates_each_cadence_near_session_with_history_and_client_notice(admin_case, frequency):
    from appointment_bot.database_models import MeetingHistoryChange
    from appointment_bot.recurrence import format_schedule

    c, gateway = admin_case, admin_case.s.calendar
    draft = _regular(c, frequency)
    soon = (dt.datetime.now(gateway.timezone) + dt.timedelta(hours=2)).replace(second=0, microsecond=0)
    first = gateway.slot(gateway.add_slot("first", days=(soon.date() - gateway.today).days, hour=soon.hour, minute=soon.minute))
    second = gateway.slot(gateway.add_slot("second", days=(soon.date() - gateway.today).days + 2, hour=18)) if frequency == "twice" else None
    created = await c.scheduler.admin_book_recurring(909, 101, c.snapshot, draft, first, second)
    assert created.status == "success"
    with c.s.db.get_session() as session:
        rule = session.query(RecurringBooking).filter_by(chat_id=101).one()
        assert rule.interval_weeks == (2 if frequency == "fortnightly" else 1)
        assert rule.anchor_date == soon.date().isoformat()
        assert rule.second_time == ("18:00" if second else None)
        history = session.query(MeetingHistoryChange).filter_by(chat_id=101, action="booked").one()
        assert history.actor == "therapist" and history.actor_id == 909
        notice = session.get(NotificationOutbox, created.notification_key)
        assert notice.recipient_id == 101 and notice.status == "pending" and format_schedule(rule) in notice.text
    assert [key for key, _ in gateway.writes] == ["first"]
    assert gateway.events["first"]["extendedProperties"]["private"]["booked_by_admin"] == "909"
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_recurring(909, 101, c.snapshot, draft, first, second)
    assert len(gateway.writes) == 1


@pytest.mark.asyncio
async def test_regular_skip_allows_one_off_but_only_opposite_fortnight_can_be_reserved(admin_case):
    c, gateway = admin_case, admin_case.s.calendar
    rule_id, day = _rule(c, interval=2)
    with c.s.db.get_session() as session, session.begin():
        session.add(RecurringBookingSkip(subscription_id=rule_id, target_date=day.isoformat()))
    gateway.add_slot("skipped", days=2)
    opposite = gateway.slot(gateway.add_slot("alternate", days=9))
    assert "skipped" in _slot_ids(await c.scheduler.admin_booking_options(909, 101))
    assert not _slot_ids(await c.scheduler.admin_booking_options(909, 101, recurring=_regular(c, "weekly")))
    fortnight = _regular(c, "fortnightly")
    assert _slot_ids(await c.scheduler.admin_booking_options(909, 101, recurring=fortnight)) == {"alternate"}
    assert (await c.scheduler.admin_book_recurring(909, 101, c.snapshot, fortnight, opposite)).status == "success"


@pytest.mark.asyncio
async def test_admin_replacement_at_limit_preserves_one_offs_and_rejects_changed_second_or_profile(admin_case):
    from appointment_bot.database_models import MeetingHistoryProfile
    from appointment_bot.recurrence import rule_snapshot

    c, gateway = admin_case, admin_case.s.calendar
    rule_id, _ = _rule(c, owner=101)
    for i in range(3):
        _seed_owned(c, f"old-{i}", days=2 + 7 * i)
        gateway.events[f"old-{i}"]["extendedProperties"]["private"].update(
            booking_origin="recurring", recurring_subscription_id=str(rule_id))
    manual = deepcopy(_seed_owned(c, "manual", days=5))
    with c.s.db.get_session() as session:
        previous = rule_snapshot(session.get(RecurringBooking, rule_id))
    draft = _regular(c, "twice", previous)
    first = gateway.slot(gateway.add_slot("first", days=3))
    second = gateway.slot(gateway.add_slot("second", days=4))
    gateway.events["second"]["etag"] = '"changed"'
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_recurring(909, 101, c.snapshot, draft, first, second)
    second = gateway.slot(gateway.events["second"])
    with c.s.db.get_session() as session, session.begin():
        session.get(MeetingHistoryProfile, 101).generation = "0" * 32
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_recurring(909, 101, c.snapshot, draft, first, second)
    assert not gateway.writes
    draft = _regular(c, "twice", previous)
    result = await c.scheduler.admin_book_recurring(909, 101, c.snapshot, draft, first, second)
    assert result.status == "success" and result.cancelled_old_appointments == 3
    assert gateway.events["manual"] == manual
    assert gateway.writes[0][0] == "first"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["second", "authority", "unchanged"])
async def test_admin_recurring_pending_claim_recovers_bound_second_slot_and_actor(admin_case, monkeypatch, changed):
    c, gateway = admin_case, admin_case.s.calendar
    first = gateway.slot(gateway.add_slot("first", days=2))
    second = gateway.slot(gateway.add_slot("second", days=4))
    draft = _regular(c, "twice")
    with monkeypatch.context() as interrupt:
        interrupt.setattr(calendar, "update_event", AsyncMock(side_effect=calendar.CalendarWriteUncertainError("Synthetic")))
        result = await c.scheduler.admin_book_recurring(909, 101, c.snapshot, draft, first, second)
        assert result.status == "pending"
    service = c.scheduler._recurring.replacements
    assert len(service.pending(101)["reserved_intervals"]) == 2
    if changed == "second":
        gateway.events["second"]["etag"] = '"other"'
    elif changed == "authority":
        monkeypatch.setattr(settings, "ADMIN_IDS", [])
    result = await service.resume(101)
    assert result.status == {"second": "unchanged", "authority": "review", "unchanged": "success"}[changed]
    assert [key for key, _ in gateway.writes] == (["first"] if changed == "unchanged" else [])


@pytest.mark.asyncio
async def test_options_are_read_only_and_booking_belongs_to_client(admin_case):
    c = admin_case
    event = c.s.calendar.add_slot("free")
    c.s.calendar.events["free"]["colorId"] = "9"
    options = await c.scheduler.admin_booking_options(909, 101, expected_client=c.snapshot)
    assert _slot_ids(options) == {"free"}
    assert options["client"] == c.snapshot and not options["appointments"]
    assert not c.s.calendar.writes
    with c.s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0
    slot = next(iter(options["slots_by_date"].values()))[0]
    result = await asyncio.wait_for(c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot), timeout=2)
    assert result["booked"] is True
    stored = c.s.calendar.events[event["id"]]
    assert stored["colorId"] == "4"
    assert stored["extendedProperties"]["private"] == {
        "telegram_chat_id": "101", "booking_origin": "manual", "booked_by_admin": "909", "bot_free_color_id": "9",
        "meeting_history_operation": hashlib.sha256(f"booked:101:{event['id']}:{event['etag']}".encode()).hexdigest(),
    }
    assert c.snapshot["name"] in stored["summary"]
    assert len(c.s.calendar.writes) == 1
    notice = _notice(c.s.db, result["client_notification_key"])
    assert (notice.recipient_id, notice.subject_id, notice.status) == (101, 101, "pending")
    assert "Вы записаны" in notice.text
    c.s.bot.send_message.assert_not_awaited()
    with c.s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 3
        assert session.query(NotificationOutbox).filter_by(kind="booking").count() == 2
        note = session.query(NotificationOutbox).filter_by(kind="first_session").one()
        assert (note.recipient_id, note.subject_id, note.status) == (101, 101, "pending")
    with pytest.raises(calendar.CalendarConflictError):
        await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    assert len(c.s.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("actor, subject", [(101, 101), (True, 101), (909, 0), (909, {}), (909, True)])
async def test_actor_authorization_precedes_database_and_calendar(admin_case, mocker, actor, subject):
    c = admin_case
    get_session = mocker.patch.object(c.s.db, "get_session", side_effect=AssertionError("No DB before auth"))
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_booking_options(actor, subject)
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_appointment(actor, subject, {}, {})
    get_session.assert_not_called()
    assert not c.s.calendar.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "blocked", "profile", "move", "pause_releasing", "pause_review"])
async def test_client_guards_rechecked_on_final_confirmation(admin_case, change):
    c = admin_case
    slot = c.s.calendar.slot(c.s.calendar.add_slot("target"))
    with c.s.db.get_session() as session:
        client = session.get(Client, 101)
        if change == "deleted":
            session.delete(client)
        elif change == "blocked":
            session.add(BlockedUser(chat_id=101, blocked_by=909))
        elif change == "profile":
            client.name = "Changed synthetic profile"
        elif change == "move":
            session.add(PendingReschedule(chat_id=101, payload="{}"))
        else:
            session.add(RecurringPause(chat_id=101, rule_id=1, rule_day=1, rule_time="12:00",
                                      from_on="2030-01-01", resume_on="2030-02-01", operation="x",
                                      phase=change.removeprefix("pause_"), payload="{}"))
        session.commit()
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    assert not c.s.calendar.requests and not c.s.calendar.writes


@pytest.mark.asyncio
async def test_profile_change_during_calendar_read_is_rejected(admin_case, monkeypatch):
    c = admin_case
    slot = c.s.calendar.slot(c.s.calendar.add_slot("target"))
    real = calendar.get_raw_user_appointments

    async def reading(chat_id):
        result = await real(chat_id)
        with c.s.db.get_session() as session:
            session.get(Client, chat_id).telegram_contact = "@changed"
            session.commit()
        return result

    monkeypatch.setattr(calendar, "get_raw_user_appointments", reading)
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    assert not c.s.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["past", "now", "beyond_horizon", "started_during_read"])
async def test_only_strictly_future_within_horizon_can_be_booked(admin_case, monkeypatch, when):
    c = admin_case
    event = c.s.calendar.add_slot("target", days=31 if when == "beyond_horizon" else 2)
    if when in {"past", "now"}:
        start = c.now[0] - (dt.timedelta(seconds=1) if when == "past" else dt.timedelta())
        c.s.calendar.events["target"]["start"] = {"dateTime": start.isoformat()}
        c.s.calendar.events["target"]["end"] = {"dateTime": (start + dt.timedelta(hours=1)).isoformat()}
    slot = c.s.calendar.slot("target")
    if when == "started_during_read":
        original = calendar.get_event

        async def read(event_id):
            result = await original(event_id)
            c.now[0] = dt.datetime.fromisoformat(event["start"]["dateTime"])
            return result

        monkeypatch.setattr(calendar, "get_event", read)
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    assert not c.s.calendar.writes


@pytest.mark.asyncio
async def test_admin_can_book_inside_client_lead_time(admin_case):
    c = admin_case
    c.s.calendar.add_slot("soon")
    start = c.now[0] + dt.timedelta(minutes=30)
    event = c.s.calendar.events["soon"]
    event["start"], event["end"] = {"dateTime": start.isoformat()}, {"dateTime": (start + dt.timedelta(hours=1)).isoformat()}
    options = await c.scheduler.admin_booking_options(909, 101)
    assert _slot_ids(options) == {"soon"}
    assert not await calendar.get_free_slots(start.date().isoformat())
    result = await c.scheduler.admin_book_appointment(909, 101, c.snapshot, c.s.calendar.slot("soon"))
    assert result["booked"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["etag", "owned_free_title", "busy", "alter", "time"])
async def test_stale_or_nonfree_target_never_changes_calendar(admin_case, change):
    c = admin_case
    event = c.s.calendar.add_slot("target")
    slot = c.s.calendar.slot(event)
    target = c.s.calendar.events["target"]
    if change == "etag":
        target["etag"] = '"changed"'
    elif change == "owned_free_title":
        target["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif change == "time":
        target["start"]["dateTime"] = target["start"]["dateTime"].replace("T12:", "T11:")
    else:
        target["summary"] = "Alter: Synthetic client" if change == "alter" else "Private event"
    with pytest.raises(calendar.CalendarConflictError):
        await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    assert not c.s.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("busy_type", ["own", "other", "alter", "alter_transparent", "all_day", "malformed", "cross_midnight", "personal_15min"])
async def test_published_free_slot_allows_overlap_without_changing_other_event(admin_case, busy_type):
    c = admin_case
    slot = c.s.calendar.slot(c.s.calendar.add_slot("target", days=3, hour=0 if busy_type == "cross_midnight" else 12))
    event = _seed_owned(c, "busy", owner=101 if busy_type == "own" else 202, days=3)
    if busy_type.startswith("alter"):
        event["summary"] = "📲 Alter: Synthetic client"
        if busy_type == "alter_transparent":
            event["transparency"] = "transparent"
    elif busy_type == "all_day":
        event["start"] = {"date": (c.s.calendar.today + dt.timedelta(days=3)).isoformat()}
        event["end"] = {"date": (c.s.calendar.today + dt.timedelta(days=4)).isoformat()}
    elif busy_type == "malformed":
        # HTTP fixture must still be able to filter the event. Simulate a bad
        # response after the real bounded list rather than corrupting transport.
        pass
    elif busy_type == "cross_midnight":
        first = c.s.calendar.timezone.localize(dt.datetime.combine(c.s.calendar.today + dt.timedelta(days=2), dt.time(23, 30)))
        event["start"] = {"dateTime": first.isoformat()}
        event["end"] = {"dateTime": (first + dt.timedelta(hours=2)).isoformat()}
    elif busy_type == "personal_15min":
        event["summary"] = "Synthetic personal event"
        event["extendedProperties"]["private"] = {}
        start = dt.datetime.fromisoformat(event["start"]["dateTime"])
        event["end"] = {"dateTime": (start + dt.timedelta(minutes=15)).isoformat()}
    if busy_type == "malformed":
        event["end"] = deepcopy(event["start"])
    before = deepcopy(event)
    day = dt.datetime.fromisoformat(slot["start_obj"]["dateTime"]).date()
    client_slots = await calendar.get_free_slots(day.isoformat())
    assert {item["event_id"] for item in client_slots} == {"target"}
    for selected_date in (None, day):
        options = await c.scheduler.admin_booking_options(909, 101, selected_date=selected_date)
        assert _slot_ids(options) == {"target"}
    assert not c.s.calendar.writes
    result = await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    assert result["booked"]
    assert c.s.calendar.events["busy"] == before
    assert len(c.s.calendar.writes) == 1


@pytest.mark.asyncio
async def test_malformed_owned_appointment_is_rejected_before_ui_rendering(admin_case):
    c = admin_case
    _seed_owned(c, "bad", owner=101)
    c.s.calendar.events["bad"]["end"] = deepcopy(c.s.calendar.events["bad"]["start"])
    c.s.calendar.add_slot("target", days=3)
    with pytest.raises(AdminBookingRejected, match="не определено время"):
        await c.scheduler.admin_booking_options(909, 101)
    assert not c.s.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_days", [1, 3, 29])
@pytest.mark.parametrize("utc", [False, True])
async def test_non_session_point_markers_do_not_hide_free_month_or_become_bookable(admin_case, marker_days, utc):
    c = admin_case
    c.s.calendar.add_slot("target", days=3)
    c.s.calendar.add_slot("point", days=marker_days)
    marker = c.s.calendar.events["point"]
    marker["summary"] = "Synthetic calendar marker"
    marker["end"] = deepcopy(marker["start"])
    if utc:
        marker["end"]["dateTime"] = dt.datetime.fromisoformat(marker["end"]["dateTime"]).astimezone(dt.timezone.utc).isoformat()
    before_marker = deepcopy(marker)
    # Same calendar: the client path and admin path must both find the real slot.
    today = c.s.calendar.today
    client_slots = await calendar.get_free_slots_for_date_range(today, today + dt.timedelta(days=30))
    assert {s["event_id"] for slots in client_slots.values() for s in slots} == {"target"}
    options = await c.scheduler.admin_booking_options(909, 101)
    assert _slot_ids(options) == {"target"}
    result = await c.scheduler.admin_book_appointment(909, 101, c.snapshot, c.s.calendar.slot("target"))
    assert result["booked"]
    assert c.s.calendar.events["point"] == before_marker
    assert len(c.s.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["busy", "bot_session", "alter_session", "owner", "negative"])
async def test_changed_neighbor_does_not_revoke_published_slot_or_get_modified(admin_case, change):
    c = admin_case
    c.s.calendar.add_slot("target", days=3)
    c.s.calendar.add_slot("point", days=3)
    marker = c.s.calendar.events["point"]
    marker["summary"] = "Synthetic calendar marker"
    marker["end"] = deepcopy(marker["start"])
    options = await c.scheduler.admin_booking_options(909, 101)
    assert _slot_ids(options) == {"target"}
    if change == "busy":
        marker["end"]["dateTime"] = (dt.datetime.fromisoformat(marker["start"]["dateTime"]) + dt.timedelta(hours=1)).isoformat()
    elif change == "negative":
        marker["end"]["dateTime"] = (dt.datetime.fromisoformat(marker["start"]["dateTime"]) - dt.timedelta(minutes=1)).isoformat()
    elif change == "owner":
        marker["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    else:
        marker["summary"] = "Клиент записан (Synthetic)" if change == "bot_session" else "📲 Alter: Synthetic"
    before = deepcopy(marker)
    result = await c.scheduler.admin_book_appointment(909, 101, c.snapshot, c.s.calendar.slot("target"))
    assert result["booked"]
    assert c.s.calendar.events["point"] == before
    assert len(c.s.calendar.writes) == 1


@pytest.mark.asyncio
async def test_reserved_published_free_event_crossing_midnight_blocks_overlap(admin_case):
    c = admin_case
    _rule(c, days=2, time="23:30")
    c.s.calendar.add_slot("reserved", days=2, hour=23, minute=30)
    start = dt.datetime.fromisoformat(c.s.calendar.events["reserved"]["start"]["dateTime"])
    c.s.calendar.events["reserved"]["end"] = {"dateTime": (start + dt.timedelta(hours=2)).isoformat()}
    target = c.s.calendar.slot(c.s.calendar.add_slot("target", days=3, hour=0, minute=30))
    assert "target" not in _slot_ids(await c.scheduler.admin_booking_options(909, 101))
    with pytest.raises(AdminBookingRejected):
        await c.scheduler.admin_book_appointment(909, 101, c.snapshot, target)
    assert not c.s.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["exact", "overlap", "virtual", "own", "paused", "skipped", "fortnight_off", "second_weekday"])
async def test_recurring_reservations_include_virtual_and_overlapping_slots(admin_case, case):
    c = admin_case
    rule_id, day = _rule(c, owner=101 if case == "own" else 202, interval=2 if case == "fortnight_off" else 1,
                         second=(c.s.calendar.today + dt.timedelta(days=3)).weekday() if case == "second_weekday" else None)
    target_days = 9 if case == "fortnight_off" else 3 if case == "second_weekday" else 2
    c.s.calendar.add_slot("target", days=target_days, hour=13 if case == "virtual" else 12,
                          minute=30 if case == "overlap" else 0)
    if case == "overlap":
        c.s.calendar.add_slot("reserved", days=2, hour=12)
    if case in {"paused", "skipped"}:
        with c.s.db.get_session() as session:
            if case == "skipped":
                session.add(RecurringBookingSkip(subscription_id=rule_id, target_date=day.isoformat()))
            else:
                rule = session.get(RecurringBooking, rule_id)
                from appointment_bot.recurrence import rule_snapshot
                session.add(RecurringPause(chat_id=202, rule_id=rule_id, rule_day=day.weekday(), rule_time="12:00",
                                          from_on=day.isoformat(), resume_on=(day + dt.timedelta(days=1)).isoformat(),
                                          operation="x", phase="active", payload=json.dumps({"rule": rule_snapshot(rule)})))
            session.commit()
    allowed = case in {"own", "paused", "skipped", "fortnight_off"}
    options = await c.scheduler.admin_booking_options(909, 101)
    assert ("target" in _slot_ids(options)) is allowed
    if allowed:
        result = await c.scheduler.admin_book_appointment(909, 101, c.snapshot, c.s.calendar.slot("target"))
        assert result["booked"]
        with c.s.db.get_session() as session:
            assert session.get(RecurringBooking, rule_id) is not None
            if case == "skipped":
                assert session.get(RecurringBookingSkip, (rule_id, day.isoformat())) is not None
    else:
        with pytest.raises(AdminBookingRejected):
            await c.scheduler.admin_book_appointment(909, 101, c.snapshot, c.s.calendar.slot("target"))
        assert not c.s.calendar.writes


@pytest.mark.asyncio
async def test_client_limit_is_protected_between_two_concurrent_admin_confirmations(admin_case):
    c = admin_case
    for index in range(3):
        _seed_owned(c, f"existing-{index}", days=2 + index)
    slots = [c.s.calendar.slot(c.s.calendar.add_slot(name, days=days)) for name, days in [("one", 8), ("two", 9)]]
    results = await asyncio.wait_for(asyncio.gather(*(
        c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot) for slot in slots
    ), return_exceptions=True), timeout=3)
    assert sum(isinstance(result, dict) and result["booked"] for result in results) == 1
    assert sum(isinstance(result, BookingLimitReachedError) for result in results) == 1
    options = await c.scheduler.admin_booking_options(909, 101)
    assert options["limit_reached"] and len(options["appointments"]) == 4 and not options["slots_by_date"]
    assert len(c.s.calendar.writes) == 1


@pytest.mark.asyncio
async def test_uncertain_calendar_write_does_not_queue_or_retry(admin_case, mocker):
    c = admin_case
    slot = c.s.calendar.slot(c.s.calendar.add_slot("target"))
    write = mocker.patch.object(calendar, "update_event", new=AsyncMock(side_effect=calendar.CalendarWriteUncertainError("synthetic")))
    with pytest.raises(calendar.CalendarWriteUncertainError):
        await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    write.assert_awaited_once()
    with c.s.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0


@pytest.mark.asyncio
async def test_client_notice_survives_delivery_failure_and_restart(admin_case):
    c = admin_case
    slot = c.s.calendar.slot(c.s.calendar.add_slot("target"))
    result = await c.scheduler.admin_book_appointment(909, 101, c.snapshot, slot)
    key = result["client_notification_key"]
    original = _notice(c.s.db, key)
    c.s.bot.send_message.side_effect = TimedOut("Synthetic failure")
    assert (await c.notifications.deliver(c.s.bot, key=key))["retry"] == 1
    c.s.db.engine.dispose()
    reopened = Database(str(c.s.db.engine.url))
    try:
        restored = NotificationService(reopened, clock=lambda: c.notifications.clock() + 60)
        c.s.bot.send_message.reset_mock()
        c.s.bot.send_message.side_effect = None
        assert (await restored.deliver(c.s.bot, key=key))["sent"] == 1
        assert (await restored.deliver(c.s.bot, key=key))["sent"] == 0
        assert c.s.bot.send_message.await_args.kwargs["chat_id"] == 101
        assert c.s.bot.send_message.await_args.kwargs["text"] == original.text
        assert len(c.s.calendar.writes) == 1
    finally:
        reopened.engine.dispose()
