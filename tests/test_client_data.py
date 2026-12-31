"""Bulk self-service actions: ownership, stale previews and atomic delivery safety."""
from pathlib import Path
import secrets
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from appointment_bot import client_data as data, therapy_goals as goals, goal_reminders
from appointment_bot.backups import BackupError, DatabaseBackupService
from appointment_bot.client_admin import ClientDeletionBusyError
from appointment_bot.database_models import Client, NotificationOutbox, RecurringBooking
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import ClientRepository
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from test_therapy_goals import goal_db, CLIENT, OTHER, create  # noqa: F401


def seed(db, actor=CLIENT):
    generation = goals.view(db, actor, actor)[0]
    for kind in ("goals", "practices"):
        goals.save(db, actor, actor, kind=kind, generation=generation,
                   goal_id=secrets.token_hex(16), title="Synthetic", description="PRIVATE_TEXT")
        pref = goal_reminders.read_preference(db, actor, kind=kind)
        goal_reminders.set_preference(db, actor, kind=kind, generation=generation,
            version=pref["version"], mask=127, minute=660, now=1_900_000_000)


def coordinator(db):
    source = Path(db.engine.url.database)
    return SchedulerService(db, BookingService(db=db), DatabaseBackupService(source, source.parent / "backups"))


@pytest.mark.asyncio
async def test_therapist_bulk_reminders_cannot_clear_cards_or_apply_an_obsolete_confirmation(goal_db):
    from appointment_bot.config import settings
    actor = settings.NOTIFY_USER_ID
    seed(goal_db)
    with pytest.raises(goals.GoalRejected):
        data.preview(goal_db, CLIENT, "therapy", therapist_id=actor)
    therapy = data.preview(goal_db, CLIENT, "therapy")
    with pytest.raises(goals.GoalRejected):
        await coordinator(goal_db).apply_client_data_action(CLIENT, therapy, therapist_id=actor)
    with pytest.raises(goals.GoalRejected):
        data.preview(goal_db, CLIENT, "reminders", therapist_id=OTHER)
    preview = data.preview(goal_db, CLIENT, "reminders", therapist_id=actor)
    with goal_db.get_session() as session, session.begin():
        session.get(Client, CLIENT).second_reminder_hours = 9
    with pytest.raises(goals.GoalRejected, match="изменились"):
        await coordinator(goal_db).apply_client_data_action(CLIENT, preview, therapist_id=actor)
    assert len(goals.view(goal_db, CLIENT, CLIENT)[2]) == 1
    assert goal_reminders.read_preference(goal_db, CLIENT)["mask"] == 127


@pytest.mark.parametrize("mode", ["therapy", "reminders"])
@pytest.mark.asyncio
async def test_bulk_action_is_owned_and_preserves_other_settings_and_required_messages(goal_db, mode):
    seed(goal_db)
    seed(goal_db, OTHER)
    notification = NotificationService(goal_db)
    for recipient in (CLIENT, OTHER):
        for kind in ("therapy_goals", "therapy_practices", "next_booking", "booking", "cancellation", "reschedule"):
            notification.enqueue(f"{kind}:{recipient}", recipient, "Synthetic", subject_id=recipient)
    notification.enqueue("therapy_goals:therapist", 999, "Therapist notice")
    with goal_db.get_session() as session, session.begin():
        client = session.get(Client, CLIENT)
        client.reminder_hours, client.second_reminder_hours, client.next_booking_hours = 0.25, 24, 48
        session.add(RecurringBooking(chat_id=CLIENT, day_of_week=0, time="11:00"))
    before = data.preview(goal_db, CLIENT, mode)
    await coordinator(goal_db).apply_client_data_action(CLIENT, before)
    with goal_db.get_session() as session:
        client = session.get(Client, CLIENT)
        assert (client.reminder_hours, client.second_reminder_hours, client.next_booking_hours) == (
            (None, None, None) if mode == "reminders" else (0.25, 24, 48))
        assert session.query(RecurringBooking).filter_by(chat_id=CLIENT).count() == 1
        for row in session.query(NotificationOutbox):
            expected_off = row.recipient_id == CLIENT and row.recipient_is_client and (
                row.kind in ("therapy_goals", "therapy_practices") or (mode == "reminders" and row.kind == "next_booking"))
            assert row.status == ("suppressed" if expected_off else "pending")
            if expected_off:
                assert row.text == "" and row.lease_token is None and row.markup_json is None
    for kind in ("goals", "practices"):
        assert len(goals.view(goal_db, CLIENT, CLIENT, kind=kind)[2]) == (0 if mode == "therapy" else 1)
        assert len(goals.view(goal_db, OTHER, OTHER, kind=kind)[2]) == 1
        assert goal_reminders.read_preference(goal_db, CLIENT, kind=kind)["mask"] == 0
        assert goal_reminders.read_preference(goal_db, OTHER, kind=kind)["mask"] == 127


@pytest.mark.parametrize("change", ["add", "edit", "settings", "recreated", "foreign"])
def test_stale_or_foreign_confirmation_never_clears_current_cards(goal_db, change):
    seed(goal_db)
    expected = data.preview(goal_db, CLIENT, "therapy")
    if change == "add":
        create(goal_db)
    elif change == "edit":
        generation, _, found = goals.view(goal_db, CLIENT, CLIENT)
        card = found[0]
        goals.save(goal_db, CLIENT, CLIENT, generation=generation, goal_id=card.goal_id,
                   version=card.version, title="Fresh", description="PRIVATE_NEW")
    elif change == "settings":
        preference = goal_reminders.read_preference(goal_db, CLIENT)
        goal_reminders.set_preference(goal_db, CLIENT, generation=preference["generation"],
            version=preference["version"], mask=0, minute=660)
    elif change == "recreated":
        with goal_db.get_session() as session:
            repo = ClientRepository(session)
            repo.delete_all_user_data(CLIENT)
            repo.save(Client(chat_id=CLIENT, name="New synthetic profile"))
        seed(goal_db)
    count = len(goals.view(goal_db, CLIENT, CLIENT)[2])
    with pytest.raises(goals.GoalRejected):
        data.apply_confirmed(goal_db, OTHER if change == "foreign" else CLIENT, expected)
    assert len(goals.view(goal_db, CLIENT, CLIENT)[2]) == count


def test_reminder_preview_does_not_overwrite_new_choice_or_accept_duplicate(goal_db):
    seed(goal_db)
    expected = data.preview(goal_db, CLIENT, "reminders")
    with goal_db.get_session() as session, session.begin():
        session.get(Client, CLIENT).reminder_hours = 6
    with pytest.raises(goals.GoalRejected):
        data.apply_confirmed(goal_db, CLIENT, expected)
    fresh = data.preview(goal_db, CLIENT, "reminders")
    data.apply_confirmed(goal_db, CLIENT, fresh)
    with pytest.raises(goals.GoalRejected):
        data.apply_confirmed(goal_db, CLIENT, fresh)


@pytest.mark.parametrize("mode", ["therapy", "reminders"])
def test_database_error_rolls_back_whole_action_and_hides_payload(goal_db, caplog, mode):
    seed(goal_db)
    expected = data.preview(goal_db, CLIENT, mode)
    def fail(_connection, _cursor, statement, parameters, _context, _many):
        if statement.startswith("UPDATE notification_outbox"):
            raise OperationalError(statement, parameters, RuntimeError("PRIVATE_FAILURE"))
    event.listen(goal_db.engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(goals.GoalRejected) as caught:
            data.apply_confirmed(goal_db, CLIENT, expected)
    finally:
        event.remove(goal_db.engine, "before_cursor_execute", fail)
    assert data.preview(goal_db, CLIENT, mode) == expected
    assert len(goals.view(goal_db, CLIENT, CLIENT)[2]) == 1
    assert "PRIVATE" not in str(caught.value) + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["locked", "active", "delivery", "backup", "wrong_backup",
                                    "backup_not_created", "backup_exception", "delivery_during_backup", "changed_during_backup"])
async def test_coordinator_never_clears_during_delivery_or_without_current_backup(goal_db, guard):
    seed(goal_db)
    service = coordinator(goal_db)
    expected = data.preview(goal_db, CLIENT, "therapy")
    if guard == "locked":
        await service._client_data_lock.acquire()
    elif guard == "active":
        service._active_client_operations = 1
    elif guard == "delivery":
        service.notifications = SimpleNamespace(is_running=True)
    elif guard == "backup":
        service.backup_service = None
    elif guard == "wrong_backup":
        service.backup_service = SimpleNamespace(source_path=Path(goal_db.engine.url.database).with_name("other.sqlite3"))
    elif guard == "backup_not_created":
        service.backup_service.create_backup = Mock(return_value=SimpleNamespace(created=False))
    elif guard == "backup_exception":
        service.backup_service.create_backup = Mock(side_effect=OSError("PRIVATE_BACKUP_PATH"))
    elif guard == "delivery_during_backup":
        service.notifications = SimpleNamespace(is_running=False)
        def started():
            service.notifications.is_running = True
            return SimpleNamespace(created=True)
        service.backup_service.create_backup = Mock(side_effect=started)
    else:
        def changed():
            create(goal_db)
            return SimpleNamespace(created=True)
        service.backup_service.create_backup = Mock(side_effect=changed)
    with pytest.raises((ClientDeletionBusyError, BackupError, goals.GoalRejected)):
        await service.apply_client_data_action(CLIENT, expected)
    assert len(goals.view(goal_db, CLIENT, CLIENT)[2]) >= 1
    if guard == "locked":
        service._client_data_lock.release()
