"""Notification admin visibility and profile privacy use synthetic data only."""

from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import _clone_scenario_database

from appointment_bot.config import settings
from appointment_bot.database_models import BlockedUser, Client, NotificationOutbox
from appointment_bot.handlers import admin_panel_handlers as panel
from appointment_bot.handlers import constants as c
from appointment_bot.handlers import profile_deletion_handlers as profile
from appointment_bot.handlers.states import State
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import ClientRepository
from appointment_bot.backups import DatabaseBackupService
from appointment_bot.broadcast_service import BroadcastService
from appointment_bot.scheduler import SchedulerService


@pytest.fixture
def notification_db(tmp_path, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "admin-notifications.sqlite3")
    with db.get_session() as session:
        session.add_all([Client(chat_id=101, name="Synthetic One"), Client(chat_id=202, name="Synthetic Two")])
        session.commit()
    try:
        yield db
    finally:
        db.engine.dispose()


def admin_context(service, *, admin=True, chat_type="private", mismatched_private=False):
    user_id = settings.ADMIN_IDS[0] if admin else max(settings.ADMIN_IDS) + 100
    message = SimpleNamespace(text=panel.NOTIFICATIONS, reply_text=AsyncMock())
    chat_id = user_id + 1 if mismatched_private else user_id if chat_type == "private" else -100
    update = SimpleNamespace(
        message=message, effective_message=message, callback_query=None,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
    )
    context = SimpleNamespace(bot_data={"notifications": service}, user_data={}, args=[])
    return update, context


@pytest.mark.asyncio
async def test_admin_notification_panel_shows_counts_and_failed_attempts_without_private_payload(notification_db):
    service = NotificationService(notification_db)
    for index, status in enumerate(("pending", "sending", "sent", "failed", "suppressed")):
        key = service.enqueue(f"booking:synthetic-{index}", 101, f"PRIVATE BODY {index}", subject_id=101)
        with notification_db.get_session() as session:
            row = session.get(NotificationOutbox, key)
            row.status, row.attempts = status, index
            row.markup_json = '{"private_contact": "PRIVATE CONTACT"}'
            row.error_category = "network"
            session.commit()
    update, context = admin_context(service)
    assert await panel.dispatch(update, context) == State.ADMIN_PANEL
    rendered = "\n".join(call.args[0] for call in update.message.reply_text.await_args_list)
    for text in (
        "Ожидают отправки: 1", "Отправляются: 1", "Доставлены: 1", "Не доставлены: 1",
        "Не отправляются (доступ/профиль): 1", "Получатель 101: попыток 3",
    ):
        assert text in rendered
    assert "PRIVATE" not in rendered
    assert "Synthetic One" not in rendered
    assert "synthetic-" not in rendered
    assert context.user_data[c.UD_ADMIN_SECTION] == "system"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["direct", "dispatch"])
@pytest.mark.parametrize("access", ["nonadmin", "group", "supergroup", "mismatched_private"])
async def test_notification_panel_denies_access_before_any_database_read(entry, access):
    service = SimpleNamespace(summary=Mock(side_effect=AssertionError("Database must remain unread")),
                              list_failed=Mock(side_effect=AssertionError("Database must remain unread")))
    update, context = admin_context(
        service, admin=access != "nonadmin",
        chat_type=access if access in {"group", "supergroup"} else "private",
        mismatched_private=access == "mismatched_private",
    )
    handler = panel.show_notifications if entry == "direct" else panel.dispatch
    assert await handler(update, context) is None
    service.summary.assert_not_called()
    service.list_failed.assert_not_called()
    assert "Получатель" not in update.message.reply_text.await_args.args[0]


def test_profile_repository_purges_recipient_and_subject_queues_but_preserves_other_clients(notification_db):
    db = notification_db
    service = NotificationService(db)
    service.enqueue("booking:recipient", 101, "Deleted recipient data")
    service.enqueue("booking:subject", settings.ADMIN_IDS[0], "Deleted subject data", subject_id=101)
    service.enqueue("booking:other", 202, "Other client data", subject_id=202)
    service.enqueue("booking:other-admin", settings.ADMIN_IDS[0], "Other admin notice", subject_id=202)
    with db.get_session() as session:
        session.add(BlockedUser(chat_id=101, blocked_by=settings.ADMIN_IDS[0]))
        session.commit()
        assert ClientRepository(session).delete_all_user_data(101)
    with db.get_session() as session:
        rows = session.query(NotificationOutbox).all()
        assert {row.key for row in rows} == {"booking:other", "booking:other-admin"}
        assert session.get(Client, 101) is None
        assert session.get(Client, 202) is not None
        assert session.get(BlockedUser, 101) is not None
        assert {row.text for row in rows} == {"Other client data", "Other admin notice"}


def deletion_context(notifications, action="all"):
    query = SimpleNamespace(
        data=f"delete_confirm:{action}:deadbeef", message=SimpleNamespace(),
        answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=101))
    context = SimpleNamespace(
        bot_data={"notifications": notifications},
        user_data={c.UD_PROFILE_DELETE_TOKEN: "deadbeef", c.UD_NAME: "Synthetic One"},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )
    return update, context


def coordinate_deletion(context, db, booking):
    source = Path(db.engine.url.database)
    context.bot_data.update(
        scheduler_service=SchedulerService(
            db, booking, DatabaseBackupService(source, source.parent / "backups"),
            notifications=context.bot_data["notifications"],
        ),
        broadcast_service=BroadcastService(db),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["all", "db_only"])
async def test_profile_deletion_never_starts_destructive_work_during_delivery(action):
    update, context = deletion_context(SimpleNamespace(is_running=True), action)
    db = SimpleNamespace(get_session=Mock(side_effect=AssertionError("Database must remain untouched")))
    booking = SimpleNamespace(cancel_all_user_appointments=AsyncMock())
    result = await profile.handle_delete_confirmation(update, context, db=db, booking_service=booking)
    assert result == State.EDIT_INFO_MENU
    booking.cancel_all_user_appointments.assert_not_awaited()
    db.get_session.assert_not_called()
    assert "повторите" in update.callback_query.edit_message_text.await_args.args[0]
    assert context.user_data[c.UD_NAME] == "Synthetic One"
    assert c.UD_PROFILE_DELETE_TOKEN not in context.user_data


@pytest.mark.asyncio
async def test_profile_deletion_rechecks_after_progress_message_before_calendar_cancellation():
    notifications = SimpleNamespace(is_running=False)
    update, context = deletion_context(notifications)

    async def delivery_starts_during_progress(*args, **kwargs):
        notifications.is_running = True

    update.callback_query.edit_message_text.side_effect = delivery_starts_during_progress
    db = SimpleNamespace(get_session=Mock(side_effect=AssertionError("Database must remain untouched")))
    booking = SimpleNamespace(cancel_all_user_appointments=AsyncMock())
    result = await profile.handle_delete_confirmation(update, context, db=db, booking_service=booking)
    assert result == State.EDIT_INFO_MENU
    booking.cancel_all_user_appointments.assert_not_awaited()
    db.get_session.assert_not_called()


@pytest.mark.asyncio
async def test_profile_deletion_rechecks_after_calendar_call_before_removing_profile(notification_db):
    notifications = SimpleNamespace(is_running=False)
    update, context = deletion_context(notifications)

    async def delivery_starts_during_cancellation(chat_id):
        notifications.is_running = True
        return 1

    booking = SimpleNamespace(cancel_all_user_appointments=AsyncMock(side_effect=delivery_starts_during_cancellation))
    coordinate_deletion(context, notification_db, booking)
    result = await profile.handle_delete_confirmation(
        update, context, db=notification_db, booking_service=booking,
    )
    assert result == State.EDIT_INFO_MENU
    with notification_db.get_session() as session:
        assert session.get(Client, 101) is not None
    assert "повторите" in update.callback_query.edit_message_text.await_args.args[0]
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_notification_service_allows_database_only_profile_deletion(notification_db):
    service = NotificationService(notification_db)
    service.enqueue("booking:removed", 101, "Synthetic pending body", subject_id=101)
    update, context = deletion_context(service, "db_only")
    booking = SimpleNamespace(cancel_all_user_appointments=AsyncMock())
    coordinate_deletion(context, notification_db, booking)
    result = await profile.handle_delete_confirmation(
        update, context, db=notification_db, booking_service=booking,
    )
    assert result == State.CHOOSING
    booking.cancel_all_user_appointments.assert_not_awaited()
    with notification_db.get_session() as session:
        assert session.get(Client, 101) is None
        assert session.query(NotificationOutbox).count() == 0
