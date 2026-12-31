"""Opt-in reminders: local clock, bounded delivery, stale settings and no backlog."""

import datetime as dt
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from telegram.error import NetworkError

from appointment_bot import goal_reminders as reminders, therapy_goals as goals
from appointment_bot.client_timezones import set_timezone
from appointment_bot.database_models import BlockedUser, ClientArchive, GoalReminderPreference, NotificationOutbox
from appointment_bot.notifications import NotificationService
from test_therapy_goals import goal_db, create, CLIENT  # noqa: F401


def stamp(text):
    return int(dt.datetime.fromisoformat(text).timestamp())


@pytest.fixture
def reminder(goal_db):
    now = [stamp("2030-06-17T07:00:00+00:00")]
    delivery = NotificationService(goal_db, clock=lambda: now[0])
    service = reminders.GoalReminderService(goal_db, delivery, clock=lambda: now[0])
    return service, delivery, now


def enable(db, now, mask=127, minute=660):
    pref = reminders.read_preference(db, CLIENT)
    reminders.set_preference(db, CLIENT, generation=pref["generation"], version=pref["version"],
                             mask=mask, minute=minute, now=now)
    return reminders.read_preference(db, CLIENT)


def test_therapist_cannot_save_a_schedule_from_old_client_timezone_or_after_losing_role(goal_db, monkeypatch):
    from appointment_bot.config import settings
    therapist = settings.NOTIFY_USER_ID
    pref = reminders.read_preference(goal_db, therapist, client_id=CLIENT)
    assert set_timezone(goal_db, CLIENT, "Берлин", expected_profile=pref["generation"])
    options = dict(client_id=CLIENT, generation=pref["generation"], version=None, mask=127, minute=540)
    with pytest.raises(goals.GoalRejected, match="пояс"):
        reminders.set_preference(goal_db, therapist, expected_zone=pref["zone"], **options)
    monkeypatch.setattr(settings, "ADMIN_IDS", [])
    with pytest.raises(goals.GoalRejected, match="недоступен"):
        reminders.set_preference(goal_db, therapist, **options)
    assert reminders.read_preference(goal_db, CLIENT)["mask"] == 0


@pytest.mark.parametrize("kind", ["goals", "practices"])
def test_preferences_read_only_needed_fields_without_reloading_client(goal_db, kind):
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(goal_db.engine, "before_cursor_execute", capture)
    try:
        pref = reminders.read_preference(goal_db, CLIENT, kind=kind)
        assert pref["mask"] == 0
        assert len(statements) == 2  # Owner/current zone/block flag, then preference.
        assert not any("clients.telegram_contact" in sql for sql in statements)
        statements.clear()
        reminders.set_preference(goal_db, CLIENT, kind=kind, generation=pref["generation"],
                                 version=None, mask=127, minute=660,
                                 now=stamp("2030-06-17T07:00:00+00:00"))
        assert len(statements) == 2
    finally:
        event.remove(goal_db.engine, "before_cursor_execute", capture)
    # Read the latest zone on every operation, never a cached profile snapshot.
    assert set_timezone(goal_db, CLIENT, "Берлин", expected_profile=pref["generation"])
    assert reminders.read_preference(goal_db, CLIENT, kind=kind)["zone"] == "Europe/Berlin"
    with goal_db.get_session() as session, session.begin():
        session.add(BlockedUser(chat_id=CLIENT, blocked_by=909))
    with pytest.raises(goals.GoalRejected, match="недоступен"):
        reminders.read_preference(goal_db, CLIENT, kind=kind)
    with pytest.raises(goals.GoalRejected, match="недоступен"):
        reminders.set_preference(goal_db, CLIENT, kind=kind, generation=pref["generation"],
                                 version=None, mask=0, minute=660)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
async def test_delivery_validation_uses_one_fresh_content_free_query(goal_db, kind):
    now = [stamp("2030-06-17T07:00:00+00:00")]
    generation = goals.view(goal_db, CLIENT, CLIENT, kind=kind)[0]
    goals.save(goal_db, CLIENT, CLIENT, kind=kind, generation=generation,
               goal_id=secrets.token_hex(16), title="Synthetic", description="Synthetic")
    pref = reminders.read_preference(goal_db, CLIENT, kind=kind)
    reminders.set_preference(goal_db, CLIENT, kind=kind, generation=generation,
                             version=pref["version"], mask=127, minute=660, now=now[0])
    now[0] = reminders.read_preference(goal_db, CLIENT, kind=kind)["next_due_at"]
    delivery = NotificationService(goal_db, clock=lambda: now[0])
    service = reminders.GoalReminderService(goal_db, delivery, kind=kind, clock=lambda: now[0])
    assert await service.scan() == 1
    with goal_db.get_session() as session:
        item = session.query(NotificationOutbox.key, NotificationOutbox.recipient_id).one()
        notification = dict(key=item.key, recipient_id=item.recipient_id)
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(goal_db.engine, "before_cursor_execute", capture)
    try:
        assert await service.validate(notification) is True
        assert len(statements) == 1
        assert "clients.telegram_contact" not in statements[0]
        assert ".description" not in statements[0]
        # A later block is observed on the very next attempt, without a cache.
        with goal_db.get_session() as session, session.begin():
            session.add(BlockedUser(chat_id=CLIENT, blocked_by=909))
        statements.clear()
        assert await service.validate(notification) is False
        assert len(statements) == 1
    finally:
        event.remove(goal_db.engine, "before_cursor_execute", capture)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
async def test_scan_reads_one_content_free_owner_snapshot_and_rechecks_block(goal_db, kind):
    now = [stamp("2030-06-17T07:00:00+00:00")]
    pref = reminders.read_preference(goal_db, CLIENT, kind=kind)
    goals.save(goal_db, CLIENT, CLIENT, kind=kind, generation=pref["generation"],
               goal_id=secrets.token_hex(16), title="Synthetic", description="PRIVATE")
    reminders.set_preference(goal_db, CLIENT, kind=kind, generation=pref["generation"],
                             version=pref["version"], mask=127, minute=660, now=now[0])
    now[0] = reminders.read_preference(goal_db, CLIENT, kind=kind)["next_due_at"]
    delivery = NotificationService(goal_db, clock=lambda: now[0])
    service = reminders.GoalReminderService(goal_db, delivery, kind=kind, clock=lambda: now[0])
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(goal_db.engine, "before_cursor_execute", capture)
    try:
        assert await service.scan() == 1
        # Only candidate IDs and the current owner/preferences snapshot are read.
        assert len(statements) == 2
        assert not any(field in sql for sql in statements for field in (
            "clients.name", "clients.telegram_contact", ".description", ".title"))
        _, model = goals.models_for(kind)
        with goal_db.get_session() as session, session.begin():
            now[0] = session.get(model, CLIENT).next_due_at
            session.add(BlockedUser(chat_id=CLIENT, blocked_by=909))
        statements.clear()
        assert await service.scan() == 0
        assert len(statements) == 2  # Current block, no enqueue and no cached permission.
    finally:
        event.remove(goal_db.engine, "before_cursor_execute", capture)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
@pytest.mark.parametrize("change", ["missing_profile", "new_generation"])
async def test_scan_stops_stale_profile_preferences(goal_db, kind, change):
    from appointment_bot.database_models import MeetingHistoryProfile

    now = stamp("2030-06-17T07:00:00+00:00")
    pref = reminders.read_preference(goal_db, CLIENT, kind=kind)
    goals.save(goal_db, CLIENT, CLIENT, kind=kind, generation=pref["generation"],
               goal_id=secrets.token_hex(16), title="Synthetic", description="PRIVATE")
    reminders.set_preference(goal_db, CLIENT, kind=kind, generation=pref["generation"],
                             version=pref["version"], mask=127, minute=660, now=now)
    now = reminders.read_preference(goal_db, CLIENT, kind=kind)["next_due_at"]
    with goal_db.get_session() as session, session.begin():
        owner = session.get(MeetingHistoryProfile, CLIENT)
        if change == "missing_profile":
            session.delete(owner)
        else:
            owner.generation = secrets.token_hex(16)
    delivery = NotificationService(goal_db, clock=lambda: now)
    service = reminders.GoalReminderService(goal_db, delivery, kind=kind, clock=lambda: now)
    assert await service.scan() == 0
    with goal_db.get_session() as session:
        _, model = goals.models_for(kind)
        assert session.get(model, CLIENT).next_due_at is None
        assert session.query(NotificationOutbox).count() == 0


@pytest.mark.asyncio
async def test_default_off_one_neutral_reminder_and_restart_dedup(goal_db, reminder):
    service, delivery, now = reminder
    create(goal_db)
    create(goal_db)
    assert set_timezone(goal_db, CLIENT, "Берлин")
    assert reminders.read_preference(goal_db, CLIENT)["mask"] == 0
    assert await service.scan() == 0
    now[0] = stamp("2030-03-29T20:00:00+00:00")
    enable(goal_db, now[0], minute=8 * 60 + 45)
    bot = AsyncMock()
    # 08:45 in Berlin, Saturday through Monday across the spring clock change.
    for due in ("2030-03-30T07:45:00+00:00", "2030-03-31T06:45:00+00:00", "2030-04-01T06:45:00+00:00"):
        assert reminders.read_preference(goal_db, CLIENT)["next_due_at"] == stamp(due)
        now[0] = stamp(due) - 1
        assert await service.scan() == 0
        now[0] += 1
        assert await service.scan() == 1
        service = reminders.GoalReminderService(goal_db, delivery, clock=lambda: now[0])
        assert await service.scan() == 0
        assert (await delivery.deliver(bot))["sent"] == 1
        assert (await delivery.deliver(bot))["sent"] == 0
    assert bot.send_message.await_count == 3
    assert "PRIVATE" not in str(bot.send_message.await_args)
    assert bot.send_message.await_args.kwargs["protect_content"] is True


@pytest.mark.asyncio
async def test_saving_same_schedule_keeps_due_and_queued_reminder(goal_db, reminder):
    service, delivery, now = reminder
    create(goal_db)
    original = enable(goal_db, now[0])
    now[0] = original["next_due_at"] + 5
    # A second Save can land either side of the scheduler's scan.
    assert enable(goal_db, now[0]) == original
    assert await service.scan() == 1
    queued = reminders.read_preference(goal_db, CLIENT)
    assert enable(goal_db, now[0]) == queued
    assert (await delivery.deliver(AsyncMock()))["sent"] == 1
    assert await service.scan() == 0
    assert (await delivery.deliver(AsyncMock()))["sent"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["off", "time", "zone", "deleted_goal", "expired", "missing_validator", "blocked", "deleted_profile"])
async def test_queued_notification_rechecks_current_state(goal_db, reminder, change):
    service, delivery, now = reminder
    generation, goal = create(goal_db)
    pref = enable(goal_db, now[0])
    now[0] = pref["next_due_at"]
    assert await service.scan() == 1
    if change in ("off", "time"):
        enable(goal_db, now[0], mask=0 if change == "off" else 127, minute=720)
    elif change == "zone":
        assert set_timezone(goal_db, CLIENT, "Берлин", expected_profile=generation)
    elif change == "deleted_goal":
        goals.remove(goal_db, CLIENT, CLIENT, generation=generation, goal_id=goal.goal_id, version=goal.version)
    elif change == "expired":
        now[0] += 3601
    elif change == "blocked":
        with goal_db.get_session() as session, session.begin():
            session.add(BlockedUser(chat_id=CLIENT, blocked_by=909))
    elif change == "deleted_profile":
        from appointment_bot.repositories import ClientRepository
        with goal_db.get_session() as session:
            ClientRepository(session).delete_all_user_data(CLIENT)
    else:
        delivery = NotificationService(goal_db, clock=lambda: now[0])
    bot = AsyncMock()
    await delivery.deliver(bot)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_is_only_list_filter_and_same_day_change_never_doubles(goal_db, reminder):
    service, delivery, now = reminder
    create(goal_db)
    with goal_db.get_session() as session, session.begin():
        session.add(ClientArchive(chat_id=CLIENT, archived=True, version="a" * 32, updated_by=909, updated_at=1))
    pref = enable(goal_db, now[0])
    now[0] = pref["next_due_at"]
    assert await service.scan() == 1
    assert (await delivery.deliver(AsyncMock()))["sent"] == 1
    pref = enable(goal_db, now[0], minute=720)
    assert pref["next_due_at"] == stamp("2030-06-18T09:00:00+00:00")
    now[0] = stamp("2030-06-17T09:00:00+00:00")
    assert await service.scan() == 0
    now[0] = pref["next_due_at"]
    assert await service.scan() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
@pytest.mark.parametrize("phase", ["unclaimed", "sent", "sending", "retry", "missing"])
async def test_changed_time_advertises_real_delivery_day_and_never_replays_ambiguous_send(goal_db, kind, phase):
    now = [stamp("2030-06-17T07:00:00+00:00")]
    generation = goals.view(goal_db, CLIENT, CLIENT, kind=kind)[0]
    goals.save(goal_db, CLIENT, CLIENT, kind=kind, generation=generation, goal_id=secrets.token_hex(16),
               title="Synthetic", description="Synthetic")
    delivery = NotificationService(goal_db, clock=lambda: now[0])
    service = reminders.GoalReminderService(goal_db, delivery, kind=kind, clock=lambda: now[0])

    def configure(minute, mask=127):
        pref = reminders.read_preference(goal_db, CLIENT, kind=kind)
        reminders.set_preference(goal_db, CLIENT, kind=kind, generation=pref["generation"],
                                 version=pref["version"], mask=mask, minute=minute, now=now[0])
        return reminders.read_preference(goal_db, CLIENT, kind=kind)["next_due_at"]

    now[0] = configure(660)
    assert await service.scan() == 1
    if phase == "sent":
        assert (await delivery.deliver(AsyncMock()))["sent"] == 1
    elif phase == "sending":
        assert delivery._claim() is not None
    elif phase == "retry":
        assert (await delivery.deliver(AsyncMock(send_message=AsyncMock(side_effect=NetworkError("offline")))))["retry"] == 1
    elif phase == "missing":
        with goal_db.get_session() as session, session.begin():
            session.query(NotificationOutbox).delete()
    # Off/on and another time change must not lose or reset delivery evidence.
    assert configure(660, mask=0) is None
    configure(720)
    due = configure(900)
    today = stamp("2030-06-17T12:00:00+00:00")
    assert due == today + (0 if phase == "unclaimed" else 86400)
    now[0] = today
    assert await service.scan() == (1 if phase == "unclaimed" else 0)
    bot = AsyncMock()
    assert (await delivery.deliver(bot))["sent"] == (1 if phase == "unclaimed" else 0)
    now[0] = today + 86400
    assert await service.scan() == 1
    assert (await delivery.deliver(bot))["sent"] == 1
    assert await service.scan() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
@pytest.mark.parametrize("sent", [False, True])
async def test_timezone_change_respects_used_day_but_can_replace_unclaimed_queue(goal_db, monkeypatch, kind, sent):
    now = [stamp("2030-06-17T07:00:00+00:00")]
    monkeypatch.setattr(reminders, "time", SimpleNamespace(time=lambda: now[0]))
    generation = goals.view(goal_db, CLIENT, CLIENT, kind=kind)[0]
    goals.save(goal_db, CLIENT, CLIENT, kind=kind, generation=generation, goal_id=secrets.token_hex(16),
               title="Synthetic", description="Synthetic")
    pref = reminders.read_preference(goal_db, CLIENT, kind=kind)
    reminders.set_preference(goal_db, CLIENT, kind=kind, generation=generation, version=pref["version"],
                             mask=127, minute=660, now=now[0])
    delivery = NotificationService(goal_db, clock=lambda: now[0])
    service = reminders.GoalReminderService(goal_db, delivery, kind=kind, clock=lambda: now[0])
    now[0] += 3600  # 11:00 Moscow / 10:00 Berlin.
    assert await service.scan() == 1
    if sent:
        assert (await delivery.deliver(AsyncMock()))["sent"] == 1
    assert set_timezone(goal_db, CLIENT, "Берлин", expected_profile=generation)
    due = reminders.read_preference(goal_db, CLIENT, kind=kind)["next_due_at"]
    assert due == stamp("2030-06-17T09:00:00+00:00") + (86400 if sent else 0)
    now[0] = due
    assert await service.scan() == 1
    assert (await delivery.deliver(AsyncMock()))["sent"] == 1


@pytest.mark.asyncio
async def test_no_goals_and_long_downtime_never_catch_up(goal_db, reminder):
    service, delivery, now = reminder
    pref = enable(goal_db, now[0])
    now[0] = pref["next_due_at"]
    assert await service.scan() == 0
    create(goal_db)
    now[0] += 10 * 86400 + 7200
    assert await service.scan() == 0
    with goal_db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 0
        assert session.get(GoalReminderPreference, CLIENT).next_due_at > now[0]


def test_stale_setting_cannot_reenable_after_off(goal_db, reminder):
    _, _, now = reminder
    pref = enable(goal_db, now[0])
    enable(goal_db, now[0], mask=0)
    with pytest.raises(goals.GoalRejected, match="уже изменилась"):
        reminders.set_preference(goal_db, CLIENT, generation=pref["generation"], version=pref["version"],
                                mask=127, minute=660, now=now[0])
    assert reminders.read_preference(goal_db, CLIENT)["mask"] == 0


@pytest.mark.parametrize("zone,now,expected", [
    ("Europe/Berlin", "2030-03-30T23:00:00+00:00", "2030-03-31T01:00:00+00:00"),
    ("Europe/Berlin", "2030-10-26T22:00:00+00:00", "2030-10-27T00:30:00+00:00"),
    ("Europe/Berlin", "2030-10-27T00:45:00+00:00", "2030-10-28T01:30:00+00:00"),
    ("UTC+05:30", "2030-06-16T19:00:00+00:00", "2030-06-16T21:00:00+00:00"),
])
def test_dst_gap_fold_and_fixed_offsets(zone, now, expected):
    assert reminders.next_due(127, 150, zone, stamp(now)) == stamp(expected)


@pytest.mark.parametrize("zone,now,excluded,mask,expected", [
    ("Europe/Berlin", "2030-03-30T23:00:00+00:00", "2030-03-31", 127, "2030-04-01T00:30:00+00:00"),
    ("Europe/Berlin", "2030-10-26T22:00:00+00:00", "2030-10-27", 127, "2030-10-28T01:30:00+00:00"),
    ("Europe/Berlin", "2030-03-30T23:00:00+00:00", "2030-03-31", 64, "2030-04-07T00:30:00+00:00"),
    ("UTC-12:00", "2030-06-17T11:31:00+00:00", "2030-06-18", 2, "2030-06-25T14:30:00+00:00"),
])
def test_used_local_day_is_skipped_across_dst_date_line_and_weekly_schedule(zone, now, excluded, mask, expected):
    assert reminders.next_due(mask, 150, zone, stamp(now), exclude_date=excluded) == stamp(expected)


@pytest.mark.asyncio
async def test_optional_retry_does_not_block_booking_confirmation(goal_db, reminder):
    _, delivery, now = reminder
    create(goal_db)
    delivery.enqueue("therapy_goals:test", CLIENT, "neutral", subject_id=CLIENT)
    delivery.enqueue("booking:test", CLIENT, "confirmation", subject_id=CLIENT)
    with goal_db.get_session() as session, session.begin():
        session.get(NotificationOutbox, "therapy_goals:test").due_at = now[0] + 3600
    bot = AsyncMock()
    await delivery.deliver(bot)
    assert bot.send_message.await_args.kwargs["text"] == "confirmation"


@pytest.mark.asyncio
async def test_scheduler_scans_using_existing_monitored_delivery_cycle(goal_db, reminder):
    from appointment_bot.scheduler import SchedulerService
    from appointment_bot.services import BookingService
    service, delivery, now = reminder
    create(goal_db)
    pref = enable(goal_db, now[0])
    now[0] = pref["next_due_at"]
    scheduler = SchedulerService(goal_db, BookingService(db=goal_db, notifications=delivery),
                                 notifications=delivery, goal_reminders=service)
    scheduler._recover_meeting_history = AsyncMock()
    scheduler._run_housekeeping = AsyncMock()
    from types import SimpleNamespace
    context = SimpleNamespace(bot=AsyncMock())
    await scheduler.scan_goal_reminders(context)
    await scheduler.deliver_notifications(context)
    await scheduler.scan_goal_reminders(context)
    await scheduler.deliver_notifications(context)
    context.bot.send_message.assert_awaited_once()
