"""Подтверждённое удаление клиентских данных с обязательной резервной копией."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from .backups import BackupError
from .database_models import (
    Broadcast, BroadcastRecipient, Client, RecurringBooking, RecurringBookingNotice,
    RecurringBookingSkip, SentReminder, PendingReschedule, PendingRecurringOperation, NotificationOutbox,
    WaitlistOffer, WaitlistSubscription,
    RecurringPause,
    AppointmentActivity,
    ClientSessionLink, ClientBookingState, SessionAttendance, ClientArchive,
    MeetingRecord, MeetingHistoryChange, MeetingHistoryProfile,
    TherapyGoal, GoalReminderPreference, TherapyPractice, PracticeReminderPreference,
)
from .repositories import DatabaseOperationError


class ClientListChangedError(DatabaseOperationError):
    """Состав клиентов или их настройки изменились после подтверждения."""


class ClientDeletionBusyError(DatabaseOperationError):
    """Фоновая работа ещё использует удаляемые данные."""


@dataclass(frozen=True)
class ClientDeletionSnapshot:
    target_chat_id: int | None
    count: int
    fingerprint: str


@dataclass(frozen=True)
class ClientDeletionResult:
    chat_ids: tuple[int, ...]
    backup_path: Path


class ClientAdminRepository:
    def __init__(self, session):
        self.session = session

    def snapshot(self, target_chat_id: int | None = None) -> ClientDeletionSnapshot:
        try:
            query = self.session.query(
                Client.chat_id, Client.name, Client.telegram_contact, Client.reminder_hours,
                Client.second_reminder_hours, Client.timezone_name,
                Client.next_booking_hours, Client.next_booking_since,
                RecurringBooking.id, RecurringBooking.day_of_week, RecurringBooking.time,
                RecurringBooking.interval_weeks, RecurringBooking.anchor_date,
                RecurringBooking.second_day_of_week, RecurringBooking.second_time,
                ClientSessionLink.version, ClientBookingState.first_operation, ClientBookingState.created_at,
                ClientArchive.archived, ClientArchive.version,
            ).outerjoin(RecurringBooking, Client.chat_id == RecurringBooking.chat_id).outerjoin(
                ClientSessionLink, Client.chat_id == ClientSessionLink.chat_id,
            ).outerjoin(ClientBookingState, Client.chat_id == ClientBookingState.chat_id).outerjoin(
                ClientArchive, Client.chat_id == ClientArchive.chat_id,
            )
            if target_chat_id is not None:
                query = query.filter(Client.chat_id == target_chat_id)
            rows = [tuple(row) for row in query.order_by(Client.chat_id).all()]
            # New shared text/preferences invalidate an older deletion preview;
            # fingerprint identifiers/versions only, never copy the private text.
            revisions = []
            for model in (TherapyGoal, GoalReminderPreference, TherapyPractice, PracticeReminderPreference):
                columns = (model.chat_id, model.goal_id, model.version) if hasattr(model, "goal_id") else (model.chat_id, model.version)
                query = self.session.query(*columns)
                if target_chat_id is not None:
                    query = query.filter(model.chat_id == target_chat_id)
                revisions.append([tuple(row) for row in query.order_by(*columns[:-1])])
            payload = json.dumps((rows, revisions), ensure_ascii=True, separators=(",", ":")).encode()
            return ClientDeletionSnapshot(target_chat_id, len(rows), hashlib.sha256(payload).hexdigest())
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось проверить состав клиентов.") from None

    def ensure_idle_broadcasts(self) -> None:
        try:
            if self.session.query(MeetingHistoryChange.operation_id).filter_by(phase="pending").first():
                raise ClientDeletionBusyError("Сначала дождитесь проверки последнего изменения встречи.")
            if self.session.query(PendingReschedule.chat_id).first():
                raise ClientDeletionBusyError("Сначала дождитесь завершения переноса записи.")
            if self.session.query(PendingRecurringOperation.chat_id).first():
                raise ClientDeletionBusyError("Сначала дождитесь проверки изменения регулярного расписания.")
            if self.session.query(RecurringPause.chat_id).filter_by(phase="releasing").first():
                raise ClientDeletionBusyError("Сначала дождитесь проверки отмен на время перерыва.")
            if self.session.query(Broadcast.id).filter(Broadcast.status.in_(["pending", "running"])).first():
                raise ClientDeletionBusyError("Сначала завершите или отмените активную рассылку.")
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось проверить активные рассылки.") from None

    def delete_confirmed(self, expected: ClientDeletionSnapshot) -> tuple[int, ...]:
        """Проверяет снимок и удаляет зависимые строки в одной транзакции SQLite."""
        try:
            self.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            self.ensure_idle_broadcasts()
            if not expected.count or self.snapshot(expected.target_chat_id) != expected:
                raise ClientListChangedError("Клиентская база изменилась. Подтвердите актуальный список.")
            query = self.session.query(Client.chat_id)
            if expected.target_chat_id is not None:
                query = query.filter(Client.chat_id == expected.target_chat_id)
            chat_ids = tuple(row[0] for row in query.order_by(Client.chat_id).all())

            if expected.target_chat_id is None:
                # Схема, настройки и история самих рассылок остаются. Удаляются
                # также осиротевшие служебные строки прежних клиентов.
                for model in (TherapyPractice, PracticeReminderPreference, TherapyGoal, GoalReminderPreference, MeetingHistoryChange, MeetingRecord, MeetingHistoryProfile,
                              RecurringBookingNotice, RecurringBookingSkip, RecurringBooking,
                              SentReminder, BroadcastRecipient, NotificationOutbox,
                              WaitlistOffer, WaitlistSubscription, RecurringPause, AppointmentActivity,
                              ClientSessionLink, ClientBookingState, SessionAttendance, ClientArchive, Client):
                    self.session.query(model).delete(synchronize_session=False)
            else:
                chat_id = expected.target_chat_id
                self.session.query(NotificationOutbox).filter(
                    (NotificationOutbox.subject_id == chat_id) | (NotificationOutbox.recipient_id == chat_id),
                ).delete(synchronize_session=False)
                rule_ids = self.session.query(RecurringBooking.id).filter_by(chat_id=chat_id)
                for model in (RecurringBookingNotice, RecurringBookingSkip):
                    self.session.query(model).filter(model.subscription_id.in_(rule_ids)).delete(synchronize_session=False)
                for model in (TherapyPractice, PracticeReminderPreference, TherapyGoal, GoalReminderPreference, MeetingHistoryChange, MeetingRecord, MeetingHistoryProfile,
                              RecurringBooking, SentReminder, BroadcastRecipient,
                              WaitlistOffer, WaitlistSubscription, RecurringPause, AppointmentActivity,
                              ClientSessionLink, ClientBookingState, SessionAttendance, ClientArchive, Client):
                    self.session.query(model).filter_by(chat_id=chat_id).delete(synchronize_session=False)
            self.session.commit()
            return chat_ids
        except DatabaseOperationError:
            self.session.rollback()
            raise
        except SQLAlchemyError:
            self.session.rollback()
            raise DatabaseOperationError("Удаление отменено, изменения базы отменены.") from None


async def delete_client_profiles(db, backup_service, expected: ClientDeletionSnapshot, broadcast_service):
    """Вызывается под общей блокировкой планировщика; календарь не меняет."""
    if backup_service is None:
        raise BackupError("Сервис резервного копирования не настроен.")
    if Path(db.engine.url.database).resolve() != backup_service.source_path.resolve():
        raise BackupError("Резервное копирование настроено для другой базы.")
    if broadcast_service is None or broadcast_service.is_running:
        raise ClientDeletionBusyError("Сервис рассылки занят или недоступен.")
    session = db.get_session()
    try:
        repo = ClientAdminRepository(session)
        repo.ensure_idle_broadcasts()
        if repo.snapshot(expected.target_chat_id) != expected:
            raise ClientListChangedError("Клиентская база изменилась.")
    finally:
        session.close()
    # Не используем дневную копию: она могла быть создана до последних изменений.
    backup = await asyncio.to_thread(backup_service.create_backup)
    if not backup.created:
        raise BackupError("Не создана свежая резервная копия.")
    # Во время копирования могла стартовать уже поставленная в очередь рассылка.
    if broadcast_service.is_running:
        raise ClientDeletionBusyError("Сейчас выполняется рассылка.")
    session = db.get_session()
    try:
        chat_ids = ClientAdminRepository(session).delete_confirmed(expected)
    finally:
        session.close()
    return ClientDeletionResult(chat_ids, backup.path)
