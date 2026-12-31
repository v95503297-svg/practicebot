"""Category isolation and lifecycle; all data are synthetic, all sends mocked."""

import secrets
from unittest.mock import AsyncMock, Mock

import pytest

from appointment_bot import therapy_goals as cards, goal_reminders as reminders
from appointment_bot.client_admin import ClientAdminRepository, ClientListChangedError
from appointment_bot.client_timezones import set_timezone
from appointment_bot.database_models import Client, BlockedUser, TherapyPractice, PracticeReminderPreference
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import ClientRepository
from test_therapy_goals import goal_db, create, CLIENT, OTHER, ADMIN, TECH_ADMIN  # noqa: F401


def practice(db):
    generation = cards.view(db, CLIENT, CLIENT, kind="practices")[0]
    return generation, cards.save(db, CLIENT, CLIENT, kind="practices", generation=generation,
        goal_id=secrets.token_hex(16), title="Синтетическая практика", description="PRIVATE_PRACTICE")


def configure(db, now, kind, mask=127):
    pref = reminders.read_preference(db, CLIENT, kind=kind)
    reminders.set_preference(db, CLIENT, kind=kind, generation=pref["generation"], version=pref["version"],
                             mask=mask, minute=660, now=now)
    return reminders.read_preference(db, CLIENT, kind=kind)


def test_independent_cards_both_authors_stale_edits_and_foreign_identity(goal_db):
    generation, goal = create(goal_db)
    _, item = practice(goal_db)
    changed = cards.save(goal_db, ADMIN, CLIENT, kind="practices", admin=True, generation=generation,
        goal_id=item.goal_id, version=item.version, title="Уточнение", description="Другой текст")
    assert changed.created_role == "client"
    assert cards.view(goal_db, CLIENT, CLIENT)[2][0] == goal
    with pytest.raises(cards.GoalRejected, match="уже изменена"):
        cards.save(goal_db, CLIENT, CLIENT, kind="practices", generation=generation, goal_id=item.goal_id,
                   version=item.version, title="Старое", description="Старое")
    for kind, identity, version in (("goals", item.goal_id, changed.version), ("practices", goal.goal_id, goal.version)):
        with pytest.raises(cards.GoalRejected):
            cards.read_card(goal_db, CLIENT, CLIENT, kind=kind, generation=generation, goal_id=identity, version=version)
        with pytest.raises(cards.GoalRejected):
            cards.remove(goal_db, CLIENT, CLIENT, kind=kind, generation=generation, goal_id=identity, version=version)
    cards.remove(goal_db, ADMIN, CLIENT, kind="practices", admin=True, generation=generation,
                 goal_id=changed.goal_id, version=changed.version)
    assert cards.view(goal_db, CLIENT, CLIENT, kind="practices")[2] == ()
    assert cards.view(goal_db, CLIENT, CLIENT)[2][0] == goal


@pytest.mark.parametrize("mode", ["self", "admin_one", "admin_all"])
def test_profile_cleanup_and_recreation_do_not_inherit_practices(goal_db, mode):
    generation, item = practice(goal_db)
    configure(goal_db, 1_900_000_000, "practices")
    with goal_db.get_session() as session:
        if mode == "self":
            assert ClientRepository(session).delete_all_user_data(CLIENT)
        else:
            repository = ClientAdminRepository(session)
            repository.delete_confirmed(repository.snapshot(CLIENT if mode == "admin_one" else None))
    with goal_db.get_session() as session:
        assert session.query(TherapyPractice).count() == session.query(PracticeReminderPreference).count() == 0
        ClientRepository(session).save(Client(chat_id=CLIENT, name="New synthetic profile"))
    with pytest.raises(cards.GoalRejected, match="Профиль изменился"):
        cards.save(goal_db, CLIENT, CLIENT, kind="practices", generation=generation,
                   goal_id=item.goal_id, version=item.version, title="Old", description="Old")
    assert reminders.read_preference(goal_db, CLIENT, kind="practices")["mask"] == 0


@pytest.mark.parametrize("change", ["card", "preference"])
def test_new_practice_or_preference_invalidates_deletion_preview(goal_db, change):
    with goal_db.get_session() as session:
        snapshot = ClientAdminRepository(session).snapshot(CLIENT)
    practice(goal_db) if change == "card" else configure(goal_db, 1_900_000_000, "practices")
    with goal_db.get_session() as session, pytest.raises(ClientListChangedError):
        ClientAdminRepository(session).delete_confirmed(snapshot)


@pytest.mark.parametrize("actor,kind,admin", [(OTHER, "practices", False), (TECH_ADMIN, "practices", True),
                                           (CLIENT, "untrusted_table", False)])
def test_access_and_category_fail_before_database(goal_db, monkeypatch, actor, kind, admin):
    monkeypatch.setattr(goal_db, "get_session", Mock(side_effect=AssertionError("Database access")))
    with pytest.raises(cards.GoalRejected):
        cards.view(goal_db, actor, CLIENT, kind=kind, admin=admin)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["off", "zone", "block", "delete", "missing_validator", "none"])
async def test_reminders_are_independent_and_recheck_before_delivery(goal_db, change):
    generation, item = practice(goal_db)
    create(goal_db)
    now = [1_900_000_000]
    outbox = NotificationService(goal_db, clock=lambda: now[0])
    service = reminders.GoalReminderService(goal_db, outbox, clock=lambda: now[0], kind="practices")
    goal_service = reminders.GoalReminderService(goal_db, outbox, clock=lambda: now[0])
    assert await service.scan() == await goal_service.scan() == 0
    assert reminders.read_preference(goal_db, CLIENT, kind="practices")["mask"] == 0
    pref = configure(goal_db, now[0], "practices")
    assert reminders.read_preference(goal_db, CLIENT)["mask"] == 0
    now[0] = pref["next_due_at"]
    assert await service.scan() == 1 and await service.scan() == await goal_service.scan() == 0
    if change == "off":
        configure(goal_db, now[0], "practices", mask=0)
    elif change == "zone":
        set_timezone(goal_db, CLIENT, "Берлин", expected_profile=generation)
    elif change == "block":
        with goal_db.get_session() as session, session.begin():
            session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
    elif change == "delete":
        cards.remove(goal_db, CLIENT, CLIENT, kind="practices", generation=generation,
                     goal_id=item.goal_id, version=item.version)
    elif change == "missing_validator":
        outbox = NotificationService(goal_db, clock=lambda: now[0])
    bot = AsyncMock()
    await outbox.deliver(bot)
    if change == "none":
        bot.send_message.assert_awaited_once()
        payload = bot.send_message.await_args.kwargs
        assert payload["protect_content"] and "PRIVATE" not in payload["text"]
        assert payload["reply_markup"].inline_keyboard[0][0].callback_data == "therapy_practices:open"
    else:
        bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_turning_off_practices_keeps_goal_queue_and_schedule(goal_db):
    create(goal_db)
    practice(goal_db)
    now = [1_900_000_000]
    delivery = NotificationService(goal_db, clock=lambda: now[0])
    services = [reminders.GoalReminderService(goal_db, delivery, kind=kind, clock=lambda: now[0])
                for kind in ("goals", "practices")]
    goal_pref = configure(goal_db, now[0], "goals")
    configure(goal_db, now[0], "practices")
    now[0] = goal_pref["next_due_at"]
    for service in services:
        assert await service.scan() == 1
    current_goal = reminders.read_preference(goal_db, CLIENT)
    configure(goal_db, now[0], "practices", mask=0)
    assert reminders.read_preference(goal_db, CLIENT) == current_goal
    bot = AsyncMock()
    assert (await delivery.deliver(bot))["sent"] == 1
    assert bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "therapy_goals:open"


@pytest.mark.asyncio
async def test_scheduler_runs_practice_reminders_in_existing_delivery_job(goal_db):
    from types import SimpleNamespace
    from appointment_bot.scheduler import SchedulerService
    from appointment_bot.services import BookingService
    practice(goal_db)
    now = [1_900_000_000]
    delivery = NotificationService(goal_db, clock=lambda: now[0])
    service = reminders.GoalReminderService(goal_db, delivery, kind="practices", clock=lambda: now[0])
    now[0] = configure(goal_db, now[0], "practices")["next_due_at"]
    scheduler = SchedulerService(goal_db, BookingService(db=goal_db, notifications=delivery),
                                 notifications=delivery, practice_reminders=service)
    scheduler._recover_meeting_history = AsyncMock()
    scheduler._run_housekeeping = AsyncMock()
    context = SimpleNamespace(bot=AsyncMock())
    await scheduler.scan_practice_reminders(context)
    await scheduler.deliver_notifications(context)
    await scheduler.scan_practice_reminders(context)
    await scheduler.deliver_notifications(context)
    context.bot.send_message.assert_awaited_once()


def test_populated_backup_restores_both_categories_and_their_settings(goal_db, tmp_path):
    from sqlalchemy import create_engine
    from appointment_bot.backups import DatabaseBackupService, restore_database, verify_restore
    from test_client_archive_migration import _snapshot
    create(goal_db)
    practice(goal_db)
    configure(goal_db, 1_900_000_000, "goals", mask=0)
    configure(goal_db, 1_900_000_000, "practices", mask=4)
    before = _snapshot(goal_db.engine)
    backup = DatabaseBackupService(goal_db.engine.url.database, tmp_path / "backups").create_backup()
    target = tmp_path / "restored.sqlite3"
    restore_database(backup.path, target)
    verify_restore(target)
    engine = create_engine(f"sqlite:///{target.as_posix()}")
    try:
        assert _snapshot(engine) == before
    finally:
        engine.dispose()
