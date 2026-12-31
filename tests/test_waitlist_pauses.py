"""A released recurring pause can notify others without nudging its owner back."""

import datetime as dt
from types import SimpleNamespace

import httpx
import pytest

from appointment_bot import google_calendar_client as calendar_client
from appointment_bot.database_models import BlockedUser, Client, RecurringBooking, RecurringPause, WaitlistOffer
from test_waitlist import outbox_rows, waiting


def _rule(case, *, chat_id=202, weekday, time="12:00"):
    with case.scenario.db.get_session() as session:
        row = RecurringBooking(chat_id=chat_id, day_of_week=weekday, time=time)
        session.add(row)
        session.commit()
        return SimpleNamespace(id=row.id, chat_id=chat_id, day_of_week=weekday, time=time)


def _pause(case, rule, from_on, resume_on, *, phase="active"):
    with case.scenario.db.get_session() as session:
        session.add(RecurringPause(
            chat_id=rule.chat_id, rule_id=rule.id, rule_day=rule.day_of_week, rule_time=rule.time,
            from_on=from_on.isoformat(), resume_on=resume_on.isoformat(),
            operation=f"{rule.chat_id:032x}", phase=phase, payload="{}",
        ))
        session.commit()


def _offers(case):
    with case.scenario.db.get_session() as session:
        return {row.chat_id: row.event_id for row in session.query(WaitlistOffer).all()}


@pytest.mark.asyncio
@pytest.mark.parametrize("offset,expected", [(0, 0), (7, 1), (14, 0), (21, 0)],
                         ids=["before-pause", "inside-pause", "resume-date-exclusive", "after-resume"])
async def test_only_released_dates_inside_pause_are_offered_to_another_client(waiting, offset, expected):
    start_date = waiting.scenario.calendar.today + dt.timedelta(days=2)
    waiting.scenario.calendar.add_slot("released", days=2 + offset)
    rule = _rule(waiting, weekday=start_date.weekday())
    _pause(waiting, rule, start_date + dt.timedelta(days=7), start_date + dt.timedelta(days=14))
    waiting.service.subscribe(101, [start_date.weekday()], 12 * 60, 13 * 60)

    assert (await waiting.service.scan())["enqueued"] == expected
    assert _offers(waiting) == ({101: "released"} if expected else {})
    assert (await waiting.notifications.deliver(waiting.scenario.bot))["sent"] == expected
    assert waiting.scenario.bot.send_message.await_count == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["releasing", "active", "review"])
async def test_pausing_client_can_be_offered_other_time_but_not_their_paused_hour(waiting, phase):
    first = waiting.scenario.calendar.add_slot("paused-hour")
    waiting.scenario.calendar.add_slot("different-hour", hour=14)
    date = dt.datetime.fromisoformat(first["start"]["dateTime"]).date()
    rule = _rule(waiting, weekday=date.weekday())
    _pause(waiting, rule, date, date + dt.timedelta(days=7), phase=phase)
    for chat_id in (101, 202):
        waiting.service.subscribe(chat_id, [date.weekday()], 0, 1440)

    assert (await waiting.service.scan())["enqueued"] == 2
    assert _offers(waiting) == {101: "paused-hour", 202: "different-hour"}
    assert (await waiting.notifications.deliver(waiting.scenario.bot))["sent"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("other_rule", ["active", "blocked", "orphan"])
async def test_another_unpaused_owner_still_reserves_time_unless_blocked_or_orphaned(waiting, other_rule):
    event = waiting.scenario.calendar.add_slot("released")
    date = dt.datetime.fromisoformat(event["start"]["dateTime"]).date()
    paused_rule = _rule(waiting, weekday=date.weekday())
    _pause(waiting, paused_rule, date, date + dt.timedelta(days=7))
    with waiting.scenario.db.get_session() as session:
        if other_rule != "orphan":
            session.add(Client(chat_id=303, name="Synthetic Third"))
        if other_rule == "blocked":
            session.add(BlockedUser(chat_id=303, blocked_by=1001))
        session.commit()
    _rule(waiting, chat_id=303, weekday=date.weekday())
    waiting.service.subscribe(101, [date.weekday()], 12 * 60, 13 * 60)

    expected = int(other_rule != "active")
    assert (await waiting.service.scan())["enqueued"] == expected
    assert _offers(waiting) == ({101: "released"} if expected else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", ["rule-id", "rule-day", "rule-time", "expired", "invalid-bounds", "reversed-bounds"])
async def test_stale_pause_cannot_unreserve_current_regular_rule(waiting, stale):
    event = waiting.scenario.calendar.add_slot("reserved")
    date = dt.datetime.fromisoformat(event["start"]["dateTime"]).date()
    rule = _rule(waiting, weekday=date.weekday())
    _pause(waiting, rule, date, date + dt.timedelta(days=7))
    with waiting.scenario.db.get_session() as session:
        pause = session.get(RecurringPause, 202)
        if stale == "rule-id":
            pause.rule_id += 100
        elif stale == "rule-day":
            pause.rule_day = (rule.day_of_week + 1) % 7
        elif stale == "rule-time":
            pause.rule_time = "13:00"
        elif stale == "expired":
            pause.from_on = (date - dt.timedelta(days=7)).isoformat()
            pause.resume_on = date.isoformat()
        elif stale == "invalid-bounds":
            pause.from_on = "corrupt"
        else:
            pause.from_on = (date + dt.timedelta(days=7)).isoformat()
            pause.resume_on = date.isoformat()
        session.commit()
    waiting.service.subscribe(101, [date.weekday()], 12 * 60, 13 * 60)
    assert (await waiting.service.scan())["enqueued"] == 0
    assert outbox_rows(waiting.scenario.db) == []


@pytest.mark.asyncio
async def test_scan_refreshes_pause_created_during_calendar_reads(waiting, monkeypatch):
    event = waiting.scenario.calendar.add_slot("just-released")
    date = dt.datetime.fromisoformat(event["start"]["dateTime"]).date()
    rule = _rule(waiting, weekday=date.weekday())
    waiting.service.subscribe(101, [date.weekday()], 12 * 60, 13 * 60)
    changed = False

    async def pause_during_read(request):
        nonlocal changed
        response = await waiting.scenario.calendar.handle(request)
        if not changed:
            changed = True
            _pause(waiting, rule, date, date + dt.timedelta(days=7))
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(pause_during_read), trust_env=False) as client:
        monkeypatch.setattr(calendar_client, "get_http_client", lambda: client)
        assert (await waiting.service.scan())["enqueued"] == 1
    assert changed
    assert _offers(waiting) == {101: "just-released"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["pause-ended", "another-owner"])
async def test_delivery_rechecks_pause_and_other_rule_after_await(waiting, monkeypatch, change):
    event = waiting.scenario.calendar.add_slot("released-before-validation")
    date = dt.datetime.fromisoformat(event["start"]["dateTime"]).date()
    rule = _rule(waiting, weekday=date.weekday())
    _pause(waiting, rule, date, date + dt.timedelta(days=7))
    waiting.service.subscribe(101, [date.weekday()], 12 * 60, 13 * 60)
    assert (await waiting.service.scan())["enqueued"] == 1
    changed = False

    async def reserve_during_read(request):
        nonlocal changed
        response = await waiting.scenario.calendar.handle(request)
        if request.url.path.endswith("/released-before-validation") and not changed:
            changed = True
            with waiting.scenario.db.get_session() as session:
                if change == "pause-ended":
                    session.delete(session.get(RecurringPause, 202))
                else:
                    session.add(Client(chat_id=303, name="Synthetic Third"))
                    session.add(RecurringBooking(chat_id=303, day_of_week=date.weekday(), time="12:00"))
                session.commit()
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(reserve_during_read), trust_env=False) as client:
        monkeypatch.setattr(calendar_client, "get_http_client", lambda: client)
        assert (await waiting.notifications.deliver(waiting.scenario.bot))["suppressed"] == 1
    assert changed
    waiting.scenario.bot.send_message.assert_not_awaited()
