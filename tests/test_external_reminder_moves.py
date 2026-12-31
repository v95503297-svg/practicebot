"""Fresh Calendar starts, not resource IDs/ETags, identify reminder cycles."""

import datetime as dt
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import google_calendar_services as calendar
from appointment_bot import scheduler_reminders
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database_models import Client, SentReminder
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService


@pytest.fixture
def moved(booking_scenario, monkeypatch):
    case = booking_scenario
    case.now = dt.datetime.now(DEFAULT_TIMEZONE)
    case.start = case.now + dt.timedelta(minutes=10)
    case.event = {
        "id": "externally-moved", "etag": '"first"', "status": "confirmed",
        "summary": "Клиент записан (Synthetic)",
        "start": {"dateTime": case.start.isoformat()},
        "end": {"dateTime": (case.start + dt.timedelta(minutes=55)).isoformat()},
        "extendedProperties": {"private": {"telegram_chat_id": "101"}},
    }

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return case.now.astimezone(tz)

    monkeypatch.setattr(scheduler_reminders, "datetime", SimpleNamespace(datetime=Clock))
    case.batch = AsyncMock(side_effect=lambda *a, **kw: {101: [deepcopy(case.event)]})
    monkeypatch.setattr(calendar, "get_user_appointments_batch", case.batch)
    with case.db.get_session() as session:
        session.get(Client, 101).reminder_hours = 0.25
        session.get(Client, 202).reminder_hours = None
        session.commit()
    return case


async def scan(case):
    # New instances ensure the dedupe remains valid across restarts.
    await SchedulerService(case.db, BookingService(db=case.db)).check_and_send_reminders(case.context)


def shift(case, days):
    case.start += dt.timedelta(days=days)
    case.now += dt.timedelta(days=days)
    case.event.update(
        etag='"moved"', start={"dateTime": case.start.isoformat()},
        end={"dateTime": (case.start + dt.timedelta(minutes=55)).isoformat()},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [0.25, 3, 24])
async def test_manual_calendar_move_restarts_due_reminder_once(moved, hours):
    case = moved
    case.now = case.start - dt.timedelta(hours=hours) + dt.timedelta(minutes=5)
    with case.db.get_session() as session:
        session.get(Client, 101).reminder_hours = hours
        session.commit()
    await scan(case)
    shift(case, 1)
    await scan(case)
    await scan(case)
    assert case.bot.send_message.await_count == 2
    with case.db.get_session() as session:
        row = session.get(SentReminder, (case.event["id"], 101, hours))
        assert row.occurrence_start == case.start.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["color", "description", "offset", "end"])
async def test_cosmetic_or_same_instant_change_does_not_resend(moved, change):
    await scan(moved)
    moved.event["etag"] = '"new-etag"'
    if change == "offset":
        moved.event["start"] = {"dateTime": moved.start.astimezone(dt.timezone.utc).isoformat()}
    elif change == "end":
        moved.event["end"] = {"dateTime": (moved.start + dt.timedelta(minutes=60)).isoformat()}
    else:
        moved.event["colorId" if change == "color" else "description"] = "synthetic change"
    await scan(moved)
    moved.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_receipt_binds_without_resend_then_tracks_external_moves(moved):
    with moved.db.get_session() as session:
        session.add(SentReminder(event_id=moved.event["id"], chat_id=101, reminder_hours=0.25))
        session.commit()
    await scan(moved)
    moved.bot.send_message.assert_not_awaited()
    with moved.db.get_session() as session:
        assert session.get(SentReminder, (moved.event["id"], 101, .25)).occurrence_start
    shift(moved, 1)
    await scan(moved)
    await scan(moved)
    moved.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_binding_never_reenables_disabled_reminders(moved):
    with moved.db.get_session() as session:
        session.get(Client, 101).reminder_hours = None
        session.add(SentReminder(event_id=moved.event["id"], chat_id=101, reminder_hours=.25))
        session.commit()
    await scan(moved)
    moved.batch.assert_not_awaited()
    moved.bot.send_message.assert_not_awaited()
    with moved.db.get_session() as session:
        assert session.get(Client, 101).reminder_hours is None
        assert session.get(SentReminder, (moved.event["id"], 101, .25)).occurrence_start is None


@pytest.mark.asyncio
async def test_secondary_cycle_survives_a_move_independently(moved):
    with moved.db.get_session() as session:
        session.get(Client, 101).second_reminder_hours = 24
        session.commit()
    moved.now = moved.start - dt.timedelta(hours=23)
    await scan(moved)
    moved.now = moved.start - dt.timedelta(minutes=10)
    await scan(moved)
    shift(moved, 1)
    moved.now = moved.start - dt.timedelta(hours=23)
    await scan(moved)
    moved.now = moved.start - dt.timedelta(minutes=10)
    await scan(moved)
    await scan(moved)
    assert moved.bot.send_message.await_count == 4


@pytest.mark.asyncio
async def test_failed_delivery_keeps_prior_receipt_and_retries_new_start(moved):
    from telegram.error import NetworkError
    await scan(moved)
    shift(moved, 1)
    moved.bot.send_message.side_effect = NetworkError("synthetic")
    await scan(moved)
    moved.bot.send_message.side_effect = None
    await scan(moved)
    await scan(moved)
    assert moved.bot.send_message.await_count == 3
