"""Real SQLite journal + fault-injected Calendar, never production bookings."""

import datetime as dt
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop

from appointment_bot import google_calendar_services as calendar
from appointment_bot.calendar_colors import FREE_COLOR_PROPERTY
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database import Database
from appointment_bot.database_models import Client, PendingReschedule, RecurringBooking, RecurringBookingSkip, SentReminder
from appointment_bot.repositories import ClientRepository, RecurringBookingRepository, DatabaseOperationError
from appointment_bot.rescheduling import RescheduleService, RescheduleRejected, interval, owned, private
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from appointment_bot.client_admin import ClientAdminRepository, ClientDeletionBusyError
from appointment_bot.handlers import reschedule_handlers as ui, constants as c, common_utils
from appointment_bot.handlers.states import State


def event(event_id, days, *, owner=123, hours=1):
    start = (dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(days=days)).replace(hour=12, minute=0, second=0, microsecond=0)
    item = {"id": event_id, "etag": '"v1"', "summary": settings.FREE_SLOT_SUMMARY,
            "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start + dt.timedelta(hours=hours)).isoformat()}}
    if owner:
        item.update(summary="Клиент записан (Тест)", description="Имя клиента: Тест",
                    extendedProperties={"private": {"telegram_chat_id": str(owner), "booking_origin": "manual"}})
    return item


def slot(item):
    return {"event_id": item["id"], "etag": item["etag"], "time_str": "12:00",
            "start_obj": deepcopy(item["start"]), "end_obj": deepcopy(item["end"])}


class FakeCalendar:
    def __init__(self):
        self.events = {"old": event("old", 2), "new": event("new", 3, owner=None)}
        self.writes = []
        self.failure = None  # (event_id, before/after)
        self.on_write = None

    async def get(self, event_id):
        return deepcopy(self.events.get(event_id))

    async def appointments(self, chat_id):
        return deepcopy([e for e in self.events.values() if owned(e, chat_id)])

    async def put(self, event_id, body, *, expected_etag, before_write=None):
        if before_write is not None:
            before_write()
        if self.events[event_id]["etag"] != expected_etag:
            raise calendar.CalendarConflictError("changed")
        if self.failure == (event_id, "before"):
            self.failure = None
            raise calendar.CalendarWriteUncertainError("connection lost")
        self.events[event_id] = {**deepcopy(body), "id": event_id, "etag": f'"v{len(self.writes) + 2}"'}
        self.writes.append((event_id, deepcopy(body)))
        if self.on_write:
            self.on_write(event_id)
        if self.failure == (event_id, "after"):
            self.failure = None
            raise calendar.CalendarWriteUncertainError("response lost")
        return deepcopy(self.events[event_id])


@pytest.fixture
def scenario(tmp_path, monkeypatch, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "test.sqlite3")
    with db.get_session() as session:
        session.add(Client(chat_id=123, name="Тест", reminder_hours=3))
        session.commit()
    fake = FakeCalendar()
    monkeypatch.setattr(calendar, "get_event", fake.get)
    monkeypatch.setattr(calendar, "update_event", fake.put)
    monkeypatch.setattr(calendar, "get_raw_user_appointments", fake.appointments)
    yield db, fake, RescheduleService(db)
    db.engine.dispose()


def add_rule(db, old):
    start = interval(old)[0]
    with db.get_session() as session:
        session.add(RecurringBooking(id=17, chat_id=123, day_of_week=start.weekday(), time="12:00"))
        session.commit()
    return start.date().isoformat()


@pytest.mark.asyncio
async def test_corrupted_claim_owner_cannot_release_the_clients_only_meeting(scenario, monkeypatch):
    db, fake, service = scenario
    original = deepcopy(fake.events["old"])
    fake.failure = ("new", "before")
    assert (await service.start(123, original, slot(fake.events["new"]))).status == "pending"
    with db.get_session() as session:
        row = session.get(PendingReschedule, 123)
        data = json.loads(row.payload)
        private(data["booking"])["telegram_chat_id"] = "456"
        row.payload = json.dumps(data)
        session.commit()
    fake.events["new"] = {**deepcopy(data["booking"]), "id": "new", "etag": '"foreign-claim"'}
    reader = AsyncMock(wraps=fake.get)
    monkeypatch.setattr(calendar, "get_event", reader)
    with pytest.raises(DatabaseOperationError, match="Журнал переноса"):
        await RescheduleService(db).resume(123)
    reader.assert_not_awaited()
    assert fake.events["old"] == original
    assert owned(fake.events["new"], 456)
    assert not fake.writes
    with db.get_session() as session:
        assert session.get(PendingReschedule, 123) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["claim", "release", "review"])
@pytest.mark.parametrize("damage", ["booking_owner", "booking_marker", "source_owner", "release_owner",
                                    "free_interval", "missing_target_etag", "skip_date", "envelope"])
async def test_recovery_validates_journal_relationships_before_calendar(scenario, monkeypatch, phase, damage):
    db, fake, service = scenario
    add_rule(db, fake.events["old"])
    fake.failure = ("new" if phase == "claim" else "old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    with db.get_session() as session:
        row = session.get(PendingReschedule, 123)
        data = json.loads(row.payload)
        data["phase"] = phase
        if damage in ("booking_owner", "source_owner", "release_owner"):
            key = {"booking_owner": "booking", "source_owner": "source", "release_owner": "released"}[damage]
            private(data[key])["telegram_chat_id"] = "456"
        elif damage == "booking_marker":
            private(data["booking"])["reschedule_id"] = "e" * 32
        elif damage == "free_interval":
            data["free_target"]["start"] = deepcopy(data["source"]["start"])
        elif damage == "missing_target_etag":
            del data["target"]["etag"]
        elif damage == "skip_date":
            data.update(skip=[17, "2000-01-01"], skip_created=True)
        else:
            data = [data]
        payload = row.payload = json.dumps(data)
        session.commit()
    before = deepcopy(fake.events), deepcopy(fake.writes)
    reader = AsyncMock(side_effect=AssertionError("corrupt journals must not access Calendar"))
    monkeypatch.setattr(calendar, "get_event", reader)
    with pytest.raises(DatabaseOperationError, match="Журнал переноса"):
        await RescheduleService(db).resume(123)
    reader.assert_not_awaited()
    assert (fake.events, fake.writes) == before
    with db.get_session() as session:
        assert session.get(PendingReschedule, 123).payload == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["save", "review", "finish", "release"])
async def test_stale_reschedule_operation_cannot_replace_or_remove_another_journal(scenario, action):
    db, fake, service = scenario
    fake.failure = ("new", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    original = service.pending(123)
    with db.get_session() as session:
        replacement = deepcopy(original)
        replacement["operation"] = "a" * 32 if original["operation"] != "a" * 32 else "b" * 32
        payload = json.dumps(replacement)
        session.get(PendingReschedule, 123).payload = payload
        session.commit()
    with pytest.raises(DatabaseOperationError, match="Журнал переноса изменился"):
        if action == "save":
            service._save(123, original)
        elif action == "review":
            service._review(123, original)
        elif action == "finish":
            service._finish(123, original, True)
        else:
            service._prepare_release(123, original)
    with db.get_session() as session:
        assert session.get(PendingReschedule, 123).payload == payload


@pytest.mark.asyncio
async def test_corrupt_reschedule_does_not_starve_other_clients_recovery(scenario, monkeypatch):
    db, fake, service = scenario
    fake.failure = ("old", "after")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    with db.get_session() as session:
        session.add(Client(chat_id=122, name="Synthetic damaged intent", reminder_hours=None))
        session.add(PendingReschedule(chat_id=122, payload='{"phase":"claim"}'))
        session.commit()
    scheduler = SchedulerService(db, BookingService())
    monkeypatch.setattr(scheduler.rescheduling, "pending_ids", lambda **kwargs: [122, 123])
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await scheduler.recover_reschedules(context)
    with db.get_session() as session:
        assert session.get(PendingReschedule, 122) is not None
        assert session.get(PendingReschedule, 123) is None
    assert context.bot.send_message.await_count == 2
    assert len(fake.writes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["claim", "release", "review"])
async def test_legacy_unversioned_reschedule_without_colour_fields_remains_recoverable(scenario, phase):
    db, fake, service = scenario
    fake.failure = ("new" if phase == "claim" else "old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    with db.get_session() as session:
        row = session.get(PendingReschedule, 123)
        data = json.loads(row.payload)
        data["phase"] = phase
        for field in ("booking", "released", "free_target"):
            data[field].pop("colorId", None)
            private(data[field]).pop(FREE_COLOR_PROPERTY, None)
        row.payload = json.dumps(data)
        session.commit()
    restarted = RescheduleService(db)
    assert restarted.pending(123) == data
    result = await restarted.resume(123)
    assert result.status == ("review" if phase == "review" else "success")
    assert owned(fake.events["new"], 123)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["book", "cancel"])
@pytest.mark.parametrize("corrupt", [False, True])
async def test_common_booking_service_rejects_every_pending_transfer_before_io(scenario, monkeypatch, operation, corrupt):
    db, fake, rescheduling = scenario
    fake.failure = ("new", "before")
    await rescheduling.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    if corrupt:
        with db.get_session() as session:
            session.get(PendingReschedule, 123).payload = "{damaged journal"
            session.commit()
    events = deepcopy(fake.events)
    reader = AsyncMock(side_effect=AssertionError("pending transfer must reject before Calendar GET"))
    listing = AsyncMock(side_effect=AssertionError("pending transfer must reject before Calendar list"))
    monkeypatch.setattr(calendar, "get_event", reader)
    monkeypatch.setattr(calendar, "get_raw_user_appointments", listing)
    booking = BookingService(db=db)
    with pytest.raises(DatabaseOperationError):
        if operation == "book":
            await booking.book_appointment(123, "Synthetic", None, slot(fake.events["new"]))
        else:
            await booking.cancel_appointment("old", 123)
    reader.assert_not_awaited()
    listing.assert_not_awaited()
    assert fake.events == events and not fake.writes
    with db.get_session() as session:
        assert session.get(PendingReschedule, 123) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["book", "cancel"])
async def test_intent_appearing_while_transport_waits_prevents_common_calendar_write(scenario, monkeypatch, operation):
    db, fake, _ = scenario
    events = deepcopy(fake.events)

    async def transport_ready(event_id, body, expected_etag=None, **kwargs):
        # Model a durable intent arriving while Calendar credentials/I/O wait;
        # FakeCalendar executes the real before_write callback immediately next.
        with db.get_session() as session:
            session.add(PendingReschedule(chat_id=123, payload='{"phase":"claim"}'))
            session.commit()
        return await fake.put(event_id, body, expected_etag=expected_etag, **kwargs)

    monkeypatch.setattr(calendar, "update_event", transport_ready)
    booking = BookingService(db=db)
    with pytest.raises(DatabaseOperationError):
        if operation == "book":
            await booking.book_appointment(123, "Synthetic", None, slot(fake.events["new"]), recurring_subscription_id=1)
        else:
            await booking.cancel_appointment("old", 123)
    assert fake.events == events and not fake.writes
    assert owned(fake.events["old"], 123)
    assert not owned(fake.events["new"], 123)
    with db.get_session() as session:
        assert session.get(PendingReschedule, 123) is not None


@pytest.mark.asyncio
async def test_move_at_booking_limit_claims_first_and_preserves_rule(scenario):
    db, fake, service = scenario
    date = add_rule(db, fake.events["old"])
    private(fake.events["old"]).update(booking_origin="recurring", recurring_subscription_id="17")
    for index in range(3):
        fake.events[str(index)] = event(str(index), 8 + index)
    with db.get_session() as session:
        session.add(SentReminder(event_id="new", chat_id=123, reminder_hours=3))
        session.commit()

    def assert_old_still_owned(event_id):
        if event_id == "new":
            assert owned(fake.events["old"], 123)
            assert service.pending(123)["phase"] == "claim"
        if event_id == "old":
            with db.get_session() as session:
                assert session.get(RecurringBookingSkip, (17, date)) is not None
    fake.on_write = assert_old_still_owned

    result = await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))

    assert result.status == "success"
    assert [key for key, _ in fake.writes] == ["new", "old"]
    assert len(await fake.appointments(123)) == 4
    assert private(fake.events["new"])["booking_origin"] == "manual"
    assert "recurring_subscription_id" not in private(fake.events["new"])
    with db.get_session() as session:
        rule = session.get(RecurringBooking, 17)
        assert (rule.day_of_week, rule.time) == (dt.date.fromisoformat(date).weekday(), "12:00")
        assert session.get(RecurringBookingSkip, (17, date))
        assert session.query(SentReminder).count() == 0
    assert service.pending(123) is None
    assert await service.resume(123) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("event_id,point", [("new", "before"), ("new", "after"), ("old", "before"), ("old", "after")])
async def test_restart_recovers_each_uncertain_write_exactly_once(scenario, event_id, point):
    db, fake, service = scenario
    fake.failure = (event_id, point)
    result = await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    assert result.status == "pending"
    assert owned(fake.events["old"], 123) or owned(fake.events["new"], 123)
    assert RescheduleService(db).pending(123)
    assert (await RescheduleService(db).resume(123)).status == "success"
    assert [key for key, _ in fake.writes] == ["new", "old"]


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["_prepare_release", "_finish"])
async def test_database_failure_after_calendar_write_is_recoverable(scenario, monkeypatch, step):
    db, fake, service = scenario
    monkeypatch.setattr(service, step, lambda *args: (_ for _ in ()).throw(SQLAlchemyError("disk busy")))
    with pytest.raises(SQLAlchemyError):
        await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    assert service.pending(123)
    assert (await RescheduleService(db).resume(123)).status == "success"
    assert [key for key, _ in fake.writes] == ["new", "old"]


@pytest.mark.asyncio
async def test_journal_write_failure_never_touches_calendar(scenario, monkeypatch):
    db, fake, service = scenario
    from sqlalchemy.orm import Session
    monkeypatch.setattr(Session, "commit", lambda self: (_ for _ in ()).throw(SQLAlchemyError("disk full")))
    with pytest.raises(SQLAlchemyError):
        await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    assert not fake.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["source_owner", "source_etag", "target_owner", "target_etag", "duration", "overlap", "past", "horizon"])
async def test_stale_or_invalid_choices_do_not_cancel_original(scenario, change):
    db, fake, service = scenario
    old = deepcopy(fake.events["old"])
    new_slot = slot(fake.events["new"])
    if change == "source_owner":
        private(fake.events["old"])["telegram_chat_id"] = "456"
    elif change == "source_etag":
        fake.events["old"]["etag"] = '"v99"'
    elif change == "target_owner":
        fake.events["new"] = event("new", 3, owner=456)
    elif change == "target_etag":
        fake.events["new"]["etag"] = '"v99"'
    elif change == "duration":
        new_slot = slot(event("new", 3, owner=None, hours=2))
    elif change == "overlap":
        fake.events["another"] = event("another", 3)
    elif change == "past":
        new_slot = slot(event("new", -1, owner=None))
    elif change == "horizon":
        new_slot = slot(event("new", 40, owner=None))
    with pytest.raises(RescheduleRejected):
        await service.start(123, old, new_slot)
    assert not fake.writes
    assert service.pending(123) is None


@pytest.mark.asyncio
async def test_racing_target_booking_wins_cas_and_old_is_preserved(scenario, monkeypatch):
    db, fake, service = scenario
    async def collision(event_id, body, **kwargs):
        fake.events["new"] = event("new", 3, owner=456)
        fake.events["new"]["etag"] = '"competitor"'
        raise calendar.CalendarConflictError("taken")
    monkeypatch.setattr(calendar, "update_event", collision)
    assert (await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))).status == "pending"
    assert (await service.resume(123)).status == "unchanged"
    assert owned(fake.events["old"], 123) and owned(fake.events["new"], 456)
    assert not fake.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("preexisting_skip", [False, True])
async def test_external_edit_to_original_rolls_back_only_our_new_booking_and_skip(scenario, preexisting_skip):
    db, fake, service = scenario
    date = add_rule(db, fake.events["old"])
    if preexisting_skip:
        with db.get_session() as session:
            session.add(RecurringBookingSkip(subscription_id=17, target_date=date))
            session.commit()
    fake.failure = ("old", "before")
    assert (await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))).status == "pending"
    fake.events["old"].update(etag='"edited"', description="therapist edit")
    assert (await service.resume(123)).status == "unchanged"
    assert owned(fake.events["old"], 123)
    assert fake.events["old"]["description"] == "therapist edit"
    assert not owned(fake.events["new"], 123)
    with db.get_session() as session:
        assert bool(session.get(RecurringBookingSkip, (17, date))) == preexisting_skip


@pytest.mark.asyncio
async def test_uncertain_rollback_recovers_without_duplicate_writes(scenario):
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    fake.events["old"].update(etag='"edited"', description="External change")
    fake.failure = ("new", "after")
    assert (await service.resume(123)).status == "pending"
    assert service.pending(123)["phase"] == "rollback"
    assert (await service.resume(123)).status == "unchanged"
    assert [key for key, _ in fake.writes] == ["new", "new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("started", ["source", "target", "both_finished"])
@pytest.mark.parametrize("initial_hour", [0, 23])
async def test_delayed_rollback_never_releases_started_or_finished_sessions(scenario, monkeypatch, started, initial_hour):
    from appointment_bot import rescheduling
    db, fake, service = scenario
    initial = (interval(fake.events["old"])[0] - dt.timedelta(days=2)).replace(hour=initial_hour, minute=59)
    # Make either original or destination the earlier meeting so both guards
    # are independently exercised. Keep both at least two calendar days ahead:
    # tomorrow at noon falls inside the 14-hour booking limit after 22:00 MSK.
    if started == "target":
        fake.events["old"] = event("old", 3)
        fake.events["new"] = event("new", 2, owner=None)

    class Initial(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return initial

    monkeypatch.setattr(rescheduling, "dt", SimpleNamespace(datetime=Initial, timedelta=dt.timedelta))
    fake.failure = ("old", "before")
    assert (await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))).status == "pending"
    fake.events["old"].update(etag='"edited"', description="Synthetic external edit")
    fake.failure = ("new", "before")
    assert (await service.resume(123)).status == "pending"
    assert service.pending(123)["phase"] == "rollback"
    baseline = deepcopy(fake.events)
    boundary = (max(interval(item)[1] for item in baseline.values()) if started == "both_finished"
                else interval(baseline["new" if started == "target" else "old"])[0])

    class Later(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return boundary

    monkeypatch.setattr(rescheduling, "dt", SimpleNamespace(datetime=Later, timedelta=dt.timedelta))
    assert (await RescheduleService(db).resume(123)).status == "review"
    assert service.pending(123)["phase"] == "review"
    assert fake.events == baseline
    assert [key for key, _ in fake.writes] == ["new"]


@pytest.mark.asyncio
async def test_already_applied_rollback_can_finish_journal_after_session_start(scenario, monkeypatch):
    from appointment_bot import rescheduling
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    fake.events["old"].update(etag='"edited"', description="Synthetic external edit")
    fake.failure = ("new", "after")
    assert (await service.resume(123)).status == "pending"
    assert service.pending(123)["phase"] == "rollback"
    baseline = deepcopy(fake.events)
    boundary = max(interval(item)[1] for item in baseline.values())

    class Later(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return boundary

    monkeypatch.setattr(rescheduling, "dt", SimpleNamespace(datetime=Later, timedelta=dt.timedelta))
    assert (await RescheduleService(db).resume(123)).status == "unchanged"
    assert service.pending(123) is None
    assert fake.events == baseline
    assert [key for key, _ in fake.writes] == ["new", "new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_change", ["past", "invalid_interval"])
async def test_rollback_retains_new_booking_when_external_source_is_not_future_valid(scenario, source_change):
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    if source_change == "past":
        fake.events["old"] = event("old", -1)
    else:
        fake.events["old"]["end"] = deepcopy(fake.events["old"]["start"])
    fake.events["old"]["etag"] = '"external-change"'
    baseline = deepcopy(fake.events)
    assert (await service.resume(123)).status == "review"
    assert service.pending(123)["phase"] == "review"
    assert fake.events == baseline
    assert [key for key, _ in fake.writes] == ["new"]


@pytest.mark.asyncio
async def test_ambiguous_external_change_never_deletes_last_booking_and_pauses_other_flows(scenario):
    db, fake, service = scenario
    add_rule(db, fake.events["old"])
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    del fake.events["old"]
    assert (await service.resume(123)).status == "review"
    assert owned(fake.events["new"], 123)
    assert len(fake.writes) == 1
    with db.get_session() as session:
        assert not RecurringBookingRepository(session).get_candidates()
        assert not ClientRepository(session).get_users_with_reminders()
        with pytest.raises(DatabaseOperationError):
            ClientRepository(session).delete_all_user_data(123)
        with pytest.raises(ClientDeletionBusyError):
            ClientAdminRepository(session).ensure_idle_broadcasts()
    with pytest.raises(RescheduleRejected):
        await service.start(123, fake.events["new"], slot(event("other", 4, owner=None)))
    update = SimpleNamespace(effective_user=SimpleNamespace(id=123), callback_query=SimpleNamespace(answer=AsyncMock()))
    with pytest.raises(ApplicationHandlerStop):
        await ui.build_pending_reschedule_guard(db).callback(update, SimpleNamespace())


@pytest.mark.asyncio
async def test_background_recovery_notifies_once_and_does_not_repeat_success(scenario):
    db, fake, service = scenario
    fake.failure = ("old", "after")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    scheduler = SchedulerService(db, BookingService())
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await scheduler.recover_reschedules(context)
    await scheduler.recover_reschedules(context)
    assert context.bot.send_message.await_count == 2  # Client and therapist.
    assert len(fake.writes) == 2


@pytest.mark.asyncio
async def test_active_background_task_blocks_new_transfer_before_writes(scenario):
    db, fake, service = scenario
    scheduler = SchedulerService(db, BookingService())
    async with scheduler._client_operation():
        with pytest.raises(ClientDeletionBusyError):
            await scheduler.reschedule_appointment(123, fake.events["old"], slot(fake.events["new"]))
    assert not fake.writes


def context_for_ui(db):
    query = SimpleNamespace(data="", answer=AsyncMock(), edit_message_text=AsyncMock(), message=SimpleNamespace(reply_text=AsyncMock()))
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123), callback_query=query, message=None)
    context = SimpleNamespace(user_data={c.UD_NAME: "Тест"}, bot=SimpleNamespace(send_message=AsyncMock()),
                              bot_data={"scheduler_service": SchedulerService(db, BookingService())})
    return update, context


async def click(update, context, action):
    token = context.user_data[c.UD_RESCHEDULE]["token"]
    update.callback_query.data = f"move:{action}:{token}"
    return await ui.handle_reschedule(update, context)


@pytest.mark.asyncio
async def test_full_ui_is_preview_only_until_confirm_and_replay_is_harmless(scenario, monkeypatch):
    db, fake, service = scenario
    update, context = context_for_ui(db)
    date = interval(fake.events["new"])[0].date().isoformat()
    monkeypatch.setattr(calendar, "get_free_slots_for_date_range", AsyncMock(return_value={date: [slot(fake.events["new"])]}))
    monkeypatch.setattr(calendar, "get_free_slots", AsyncMock(return_value=[slot(fake.events["new"])]))
    assert await ui.begin_reschedule(update, context) is State.RESCHEDULING
    for _ in range(3):
        await click(update, context, "pick_0")
        assert not fake.writes
    prompt = update.callback_query.edit_message_text.await_args.args[0]
    assert "Регулярное расписание" in prompt and "Старая запись" in prompt
    assert [button.text for row in update.callback_query.edit_message_text.await_args.kwargs['reply_markup'].inline_keyboard
            for button in row] == ['✅ Подтвердить перенос', 'Изменить выбор', 'Не менять запись']
    assert await click(update, context, "confirm") is State.CHOOSING
    assert len(fake.writes) == 2
    assert c.UD_RESCHEDULE not in context.user_data
    assert await ui.handle_reschedule(update, context) is State.CHOOSING
    assert len(fake.writes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["corrupted", "stale"])
async def test_confirm_ui_safely_reports_journal_error_without_losing_pending_state(scenario, monkeypatch, caplog, failure):
    db, fake, service = scenario
    update, context = context_for_ui(db)
    date = interval(fake.events["new"])[0].date().isoformat()
    monkeypatch.setattr(calendar, "get_free_slots_for_date_range", AsyncMock(return_value={date: [slot(fake.events["new"])]}))
    monkeypatch.setattr(calendar, "get_free_slots", AsyncMock(return_value=[slot(fake.events["new"])]))
    await ui.begin_reschedule(update, context)
    for _ in range(3):
        await click(update, context, "pick_0")
    # Model an intent saved while this confirmation was open. The domain
    # failure may carry sensitive diagnostics; the handler must never echo it.
    fake.failure = ("new", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    sensitive = f"SYNTHETIC-PRIVATE-JOURNAL-{failure}"
    with db.get_session() as session:
        row = session.get(PendingReschedule, 123)
        if failure == "corrupted":
            row.payload = "{broken:" + sensitive
            session.commit()
        payload = row.payload
    before = deepcopy(fake.events)
    action = AsyncMock(side_effect=DatabaseOperationError(sensitive))
    monkeypatch.setattr(context.bot_data["scheduler_service"], "reschedule_appointment", action)

    assert await click(update, context, "confirm") is State.CHOOSING
    action.assert_awaited_once()
    replies = repr([*update.callback_query.edit_message_text.await_args_list,
                    *update.callback_query.message.reply_text.await_args_list,
                    *update.callback_query.answer.await_args_list, *context.bot.send_message.await_args_list])
    assert "Перенос требует проверки. Не повторяйте действие; свяжитесь с терапевтом, чтобы проверить записи." in replies
    assert sensitive not in replies and sensitive not in caplog.text
    assert "durable intent is unavailable or inconsistent" in caplog.text
    assert c.UD_RESCHEDULE not in context.user_data
    assert fake.events == before and not fake.writes
    with db.get_session() as session:
        assert session.get(PendingReschedule, 123).payload == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["expired", "forged", "cancel", "main_menu"])
async def test_ui_expiry_cancel_and_menu_exit_never_mutate(scenario, action):
    db, fake, service = scenario
    update, context = context_for_ui(db)
    await ui.begin_reschedule(update, context)
    if action == "expired":
        context.user_data[c.UD_RESCHEDULE]["expires"] = 0
        await click(update, context, "pick_0")
    elif action == "forged":
        await click(update, context, "confirm")  # Valid token but unavailable action.
    elif action == "cancel":
        await click(update, context, "cancel")
    else:
        common_utils.clear_user_conversation_data(context)
    assert not fake.writes
    assert c.UD_RESCHEDULE not in context.user_data


@pytest.mark.asyncio
async def test_ui_pagination_uses_short_callbacks_even_with_long_event_ids(scenario):
    db, fake, service = scenario
    fake.events = {str(i): event("x" * 1024 + str(i), 2 + i) for i in range(7)}
    update, context = context_for_ui(db)
    await ui.begin_reschedule(update, context)
    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert all(len(b.callback_data.encode()) <= 64 for row in keyboard.inline_keyboard for b in row)
    assert any(b.text == "Следующие ➡️" for row in keyboard.inline_keyboard for b in row)
    await click(update, context, "page_1")
    assert "Страница 2 из 2" in update.callback_query.edit_message_text.await_args.args[0]
    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert any(b.text == "⬅️ Предыдущие" for row in keyboard.inline_keyboard for b in row)
    assert not fake.writes


@pytest.mark.asyncio
async def test_telegram_failure_after_success_falls_back_without_repeating_move(scenario, monkeypatch):
    db, fake, service = scenario
    update, context = context_for_ui(db)
    date = interval(fake.events["new"])[0].date().isoformat()
    monkeypatch.setattr(calendar, "get_free_slots_for_date_range", AsyncMock(return_value={date: [slot(fake.events["new"])]}))
    monkeypatch.setattr(calendar, "get_free_slots", AsyncMock(return_value=[slot(fake.events["new"])]))
    await ui.begin_reschedule(update, context)
    for _ in range(3):
        await click(update, context, "pick_0")
    update.callback_query.edit_message_text.side_effect = BadRequest("message cannot be edited")
    context.bot.send_message.side_effect = [BadRequest("admin unavailable"), None]
    assert await click(update, context, "confirm") is State.CHOOSING
    assert "✅ Встреча перенесена" in context.bot.send_message.await_args.kwargs["text"]
    assert len(fake.writes) == 2
    assert service.pending(123) is None
    assert c.UD_RESCHEDULE not in context.user_data


@pytest.mark.asyncio
async def test_recurring_scan_does_not_recreate_moved_occurrence(scenario, monkeypatch):
    from appointment_bot import scheduler_recurring
    db, fake, service = scenario
    date = add_rule(db, fake.events["old"])
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    monkeypatch.setattr(scheduler_recurring, "MAX_MANUAL_BOOKING_DAYS_AHEAD", 4)
    monkeypatch.setattr(calendar, "get_user_appointments_batch", AsyncMock(return_value={123: [deepcopy(fake.events["new"])]}))
    monkeypatch.setattr(calendar, "get_free_slots_for_date_range", AsyncMock(return_value={date: [slot(fake.events["old"])]}))
    booking = SimpleNamespace(book_appointment=AsyncMock(), check_booking_limit=AsyncMock(return_value=False))
    await scheduler_recurring.RecurringBookingScheduler(db, booking).process_recurring_bookings(SimpleNamespace(bot=AsyncMock()))
    booking.book_appointment.assert_not_awaited()
    assert len(fake.writes) == 2


@pytest.mark.asyncio
async def test_review_notification_is_not_repeated_every_recovery_tick(scenario):
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    del fake.events["old"]
    scheduler = SchedulerService(db, BookingService())
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await scheduler.recover_reschedules(context)
    await scheduler.recover_reschedules(context)
    assert service.pending(123)["phase"] == "review"
    assert context.bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_external_change_to_claimed_target_is_not_overwritten(scenario):
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    fake.events["new"].update(description="External change", etag='"edited"')
    assert (await service.resume(123)).status == "review"
    assert owned(fake.events["old"], 123)
    assert fake.events["new"]["description"] == "External change"
    assert len(fake.writes) == 1


def test_migration_from_previous_schema_preserves_data_and_prevents_unsafe_downgrade(tmp_path):
    from alembic import command
    from appointment_bot.migrations import _make_config, current_revision, upgrade_database
    db = Database(f"sqlite:///{(tmp_path / 'upgrade.sqlite3').as_posix()}")
    upgrade_database(db.engine, "0004_user_blocks")
    # Historical fixtures must not use columns from the current Client model.
    with db.engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (?, ?)", (123, "Тест"))
    # Keep testing the pending-reschedule guard, not later feature data guards.
    upgrade_database(db.engine, "0011_therapist_workspace")
    with db.engine.begin() as connection:
        assert connection.exec_driver_sql("SELECT name FROM clients WHERE chat_id=123").scalar_one() == "Тест"
        connection.exec_driver_sql("INSERT INTO pending_reschedules (chat_id, payload) VALUES (?, ?)", (123, "{}"))
    with db.engine.connect() as connection:
        with pytest.raises(RuntimeError, match="Finish pending"):
            command.downgrade(_make_config(connection), "0004_user_blocks")
    # Downgrading the empty outbox succeeds; the active transfer then blocks 0005.
    assert current_revision(db.engine) == "0005_pending_reschedules"
    db.engine.dispose()


@pytest.mark.asyncio
async def test_time_recommendations_do_not_cluster_around_the_meeting_being_removed(scenario, monkeypatch):
    db, fake, service = scenario
    old = event("old", 3)
    free = event("new", 3, owner=None)
    free["start"] = deepcopy(old["end"])
    free["end"] = {"dateTime": (interval(old)[1] + dt.timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(calendar, "_list_events", AsyncMock(return_value=[old, free]))
    date = interval(old)[0].date().isoformat()
    regular = await calendar.get_free_slots(date)
    moving = await calendar.get_free_slots(date, recommendation_excluded_event_id="old")
    assert regular[0]["recommended"] is True
    assert not moving[0].get("recommended", False)
    assert regular[0]["event_id"] == moving[0]["event_id"] == "new"


@pytest.mark.asyncio
async def test_long_outage_does_not_release_a_session_that_has_already_started(scenario, monkeypatch):
    from appointment_bot import rescheduling
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    after_start = interval(fake.events["old"])[1]
    original_datetime = dt.datetime
    class Later(original_datetime):
        @classmethod
        def now(cls, tz=None):
            return after_start
    monkeypatch.setattr(rescheduling, "dt", SimpleNamespace(datetime=Later, timedelta=dt.timedelta))
    assert (await service.resume(123)).status == "review"
    assert owned(fake.events["old"], 123)
    assert len(fake.writes) == 1


@pytest.mark.asyncio
async def test_calendar_sibling_instance_version_change_does_not_prevent_move(scenario):
    db, fake, service = scenario
    def change_sibling_version(event_id):
        if event_id == "new":
            fake.events["old"].update(etag='"sibling-version"', updated="2026-09-08T12:00:00Z", sequence=5)
    fake.on_write = change_sibling_version
    assert (await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))).status == "success"
    assert [key for key, _ in fake.writes] == ["new", "old"]


@pytest.mark.asyncio
async def test_even_added_external_fields_on_source_are_not_lost(scenario):
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    fake.events["old"].update(etag='"edited"', location="New room")
    assert (await service.resume(123)).status == "unchanged"
    assert fake.events["old"]["location"] == "New room"
    assert owned(fake.events["old"], 123)


@pytest.mark.asyncio
async def test_rollback_does_not_erase_external_additions_to_claimed_target(scenario):
    db, fake, service = scenario
    fake.failure = ("old", "before")
    await service.start(123, deepcopy(fake.events["old"]), slot(fake.events["new"]))
    fake.events["old"].update(etag='"edited"', location="Changed source")
    fake.events["new"].update(etag='"edited"', location="Changed target")
    assert (await service.resume(123)).status == "review"
    assert fake.events["new"]["location"] == "Changed target"
    assert len(fake.writes) == 1
