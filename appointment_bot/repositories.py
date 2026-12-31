"""Repositories that encapsulate database queries and transactions."""

import json
import logging
import time
import datetime as dt
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

from sqlalchemy import func, insert, literal, select
from sqlalchemy.exc import SQLAlchemyError

from .client_search import client_name_casefold, ensure_sqlite_name_search, normalize_name_query
from .recurrence import schedule_signature
from .reminder_settings import reminder_intervals

from .database_models import (
    BlockedUser,
    BroadcastRecipient,
    AppointmentActivity,
    MeetingRecord, MeetingHistoryChange, MeetingHistoryProfile,
    TherapyGoal, GoalReminderPreference, TherapyPractice, PracticeReminderPreference,
    ClientSessionLink,
    ClientBookingState,
    SessionAttendance,
    NotificationOutbox,
    WaitlistOffer,
    WaitlistSubscription,
    PendingReschedule,
    PendingRecurringOperation,
    Client,
    ClientArchive,
    RecurringBooking,
    RecurringBookingNotice,
    RecurringBookingSkip,
    RecurringPause,
    SentReminder,
)


logger = logging.getLogger(__name__)


class DatabaseOperationError(RuntimeError):
    """Операция с локальной базой данных не была выполнена."""


def pending_operation_chat_ids():
    """Membership-only SQL subquery; overlapping journal owners need no deduplication."""
    return select(PendingReschedule.chat_id).union_all(select(PendingRecurringOperation.chat_id))


def has_pending_booking_operation(session, chat_id):
    query = select(PendingReschedule.chat_id).where(PendingReschedule.chat_id == chat_id).union_all(
        select(PendingRecurringOperation.chat_id).where(PendingRecurringOperation.chat_id == chat_id),
    ).limit(1)
    return session.execute(query).first() is not None


def ensure_recurring_operation_settled(session, chat_id, *, operation=None):
    """Only the exact journal owner may commit its own rule transition."""
    row = session.get(PendingRecurringOperation, chat_id)
    if row is None:
        return
    if isinstance(operation, str) and operation:
        try:
            payload = json.loads(row.payload)
            phases = {"cancellation": ("intent", "release", "review"), "replacement": ("claim", "release", "review")}
            if (row.kind in phases and isinstance(payload, dict)
                    and type(payload.get("version")) is int and payload["version"] == 1
                    and type(payload.get("chat_id")) is int and payload["chat_id"] == chat_id
                    and payload.get("phase") in phases[row.kind]
                    and isinstance(payload.get("operation"), str)
                    and payload["operation"] == operation):
                return
        except (TypeError, ValueError):
            pass
    raise DatabaseOperationError("Сначала дождитесь проверки изменения регулярного расписания.")


def ensure_pause_settled(session, chat_id, *, operation=None):
    """Do not discard a durable release operation while it still has work."""
    ensure_recurring_operation_settled(session, chat_id, operation=operation)
    if session.query(PendingReschedule.chat_id).filter_by(chat_id=chat_id).first():
        raise DatabaseOperationError("Сначала дождитесь завершения переноса записи.")
    if session.query(RecurringPause.chat_id).filter_by(chat_id=chat_id, phase="releasing").first():
        raise DatabaseOperationError("Сначала дождитесь проверки отмен на время перерыва.")


@dataclass(frozen=True)
class RecurringBookingCandidate:
    """Минимальный снимок правила и клиента, независимый от сессии БД."""

    id: int
    chat_id: int
    day_of_week: int
    time: str
    client_name: str
    telegram_contact: str | None
    interval_weeks: int = 1
    anchor_date: str | None = None
    second_day_of_week: int | None = None
    second_time: str | None = None


class ClientRepository:
    """Класс для выполнения операций с таблицей клиентов."""

    def __init__(self, session):
        self.session = session

    def get_by_id(self, chat_id: int) -> Optional[Client]:
        try:
            return self.session.query(Client).filter_by(chat_id=chat_id).one_or_none()
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=ClientRepository.get_by_id error_type=%s", type(e).__name__)
            raise DatabaseOperationError(f"Не удалось прочитать клиента {chat_id}.") from None

    def save(self, client: Client) -> bool:
        try:
            self.session.add(client)
            self.session.flush()
            if client.next_booking_since <= 0:
                client.next_booking_since = int(time.time())
            # A fresh profile has its own import boundary: re-registering must
            # not resurrect a deleted client's old Calendar/history snapshots.
            from .meeting_history import ensure_profile
            ensure_profile(self.session, client.chat_id)
            self.session.commit()
            return True
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=ClientRepository.save error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError("Не удалось сохранить клиента.") from None

    def delete_by_id(self, chat_id: int) -> bool:
        """Удаляет клиента только вместе со всеми зависимыми данными."""
        return self.delete_all_user_data(chat_id)

    def delete_all_user_data(self, chat_id: int) -> bool:
        """Атомарно удаляет профиль, подписку и историю напоминаний пользователя."""
        try:
            if self.session.get(PendingReschedule, chat_id):
                raise DatabaseOperationError("Сначала дождитесь завершения переноса записи.")
            if self.session.query(MeetingHistoryChange.operation_id).filter_by(
                    chat_id=chat_id, phase="pending").first():
                raise DatabaseOperationError("Сначала дождитесь проверки последнего изменения встречи.")
            ensure_pause_settled(self.session, chat_id)
            client = self.session.query(Client).filter_by(chat_id=chat_id).one_or_none()
            if not client:
                return False
            subscription_ids = [
                row[0] for row in self.session.query(RecurringBooking.id).filter_by(chat_id=chat_id).all()
            ]
            if subscription_ids:
                self.session.query(RecurringBookingNotice).filter(
                    RecurringBookingNotice.subscription_id.in_(subscription_ids)
                ).delete(synchronize_session=False)
                self.session.query(RecurringBookingSkip).filter(
                    RecurringBookingSkip.subscription_id.in_(subscription_ids)
                ).delete(synchronize_session=False)
            self.session.query(RecurringBooking).filter_by(chat_id=chat_id).delete(synchronize_session=False)
            self.session.query(SentReminder).filter_by(chat_id=chat_id).delete(synchronize_session=False)
            self.session.query(BroadcastRecipient).filter_by(chat_id=chat_id).delete(synchronize_session=False)
            self.session.query(NotificationOutbox).filter(
                (NotificationOutbox.subject_id == chat_id) | (NotificationOutbox.recipient_id == chat_id),
            ).delete(synchronize_session=False)
            for model in (TherapyPractice, PracticeReminderPreference, TherapyGoal, GoalReminderPreference, MeetingHistoryChange, MeetingRecord, MeetingHistoryProfile,
                          WaitlistOffer, WaitlistSubscription, RecurringPause, AppointmentActivity,
                          ClientSessionLink, ClientBookingState, SessionAttendance, ClientArchive):
                self.session.query(model).filter_by(chat_id=chat_id).delete(synchronize_session=False)
            self.session.delete(client)
            self.session.commit()
            return True
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=ClientRepository.delete_all_user_data error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError(f"Не удалось удалить данные клиента {chat_id}.") from None

    def get_all_chat_ids(self) -> List[int]:
        try:
            return [result[0] for result in self.session.query(Client.chat_id).filter(
                ~Client.chat_id.in_(self.session.query(BlockedUser.chat_id)),
            ).all()]
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=ClientRepository.get_all_chat_ids error_type=%s", type(e).__name__)
            raise DatabaseOperationError("Не удалось получить список получателей.") from None

    def get_clients_page(
            self, page: int, page_size: int, *, name_query: str | None = None, archived: bool = False,
    ) -> Tuple[int, int, List[Client]]:
        """Количество, фактическая страница (с нуля), клиенты; без загрузки всей БД."""
        if page < 0 or not 1 <= page_size <= 100 or type(archived) is not bool:
            raise ValueError("Некорректные параметры страницы клиентов.")
        query_text = client_name_casefold(normalize_name_query(name_query)) if name_query is not None else None
        try:
            archived_ids = self.session.query(ClientArchive.chat_id).filter(ClientArchive.archived == 1)
            archive_filter = Client.chat_id.in_(archived_ids)
            query = self.session.query(Client).filter(archive_filter if archived else ~archive_filter)
            if query_text is not None:
                ensure_sqlite_name_search(self.session)
                # instr uses a bound literal substring, not SQL LIKE/GLOB
                # wildcards. SQLite lower()/NOCASE do not cover Cyrillic.
                query = query.filter(func.instr(func.client_name_casefold(Client.name), query_text) > 0)
            total = query.count()
            if not total:
                return 0, 0, []
            actual_page = min(page, max(0, (total - 1) // page_size))
            clients = (
                query.order_by(Client.chat_id)
                .offset(actual_page * page_size).limit(page_size).all()
            )
            return total, actual_page, clients
        except SQLAlchemyError as e:
            # SQLAlchemy exceptions include SQL and bound parameters (names).
            # Do not expose those in logs or through a chained UI exception.
            logger.error("client_page_read_failed error_type=%s", type(e).__name__)
            raise DatabaseOperationError("Не удалось получить список клиентов.") from None

    def get_users_with_reminders(self) -> List[Tuple[int, int | float]]:
        """Enabled unique intervals as legacy (client, hours) pairs, no profiles."""
        try:
            rows = self.session.query(
                Client.chat_id, Client.reminder_hours, Client.second_reminder_hours,
            ).filter(
                (Client.reminder_hours > 0) | (Client.second_reminder_hours > 0),
                ~Client.chat_id.in_(self.session.query(BlockedUser.chat_id)),
                ~Client.chat_id.in_(pending_operation_chat_ids()),
            ).all()
            return [(chat_id, hours) for chat_id, primary, secondary in rows
                    for hours in reminder_intervals(primary, secondary)]
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=ClientRepository.get_users_with_reminders error_type=%s", type(e).__name__)
            raise DatabaseOperationError("Не удалось получить настройки напоминаний.") from None


class RecurringBookingRepository:
    """Класс для выполнения операций с таблицей регулярных записей."""

    def __init__(self, session):
        self.session = session

    def get_all(self) -> List[RecurringBooking]:
        """Возвращает все активные подписки."""
        try:
            return self.session.query(RecurringBooking).all()
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingRepository.get_all error_type=%s", type(e).__name__)
            raise DatabaseOperationError("Не удалось получить регулярные записи.") from None

    def get_candidates(self) -> list[RecurringBookingCandidate]:
        """Читает правила с существующими клиентами одним запросом к БД."""
        try:
            rows = self.session.query(
                RecurringBooking.id,
                RecurringBooking.chat_id,
                RecurringBooking.day_of_week,
                RecurringBooking.time,
                Client.name,
                Client.telegram_contact,
                RecurringBooking.interval_weeks,
                RecurringBooking.anchor_date,
                RecurringBooking.second_day_of_week,
                RecurringBooking.second_time,
            ).join(
                Client, RecurringBooking.chat_id == Client.chat_id,
            ).filter(
                ~RecurringBooking.chat_id.in_(self.session.query(BlockedUser.chat_id)),
                ~RecurringBooking.chat_id.in_(pending_operation_chat_ids()),
            ).order_by(RecurringBooking.id).all()
            return [RecurringBookingCandidate(*row) for row in rows]
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingRepository.get_candidates error_type=%s", type(e).__name__)
            raise DatabaseOperationError(
                "Не удалось получить данные для продления регулярных записей."
            ) from None

    def get_by_chat_id(self, chat_id: int) -> Optional[RecurringBooking]:
        """Находит подписку пользователя."""
        try:
            return self.session.query(RecurringBooking).filter_by(chat_id=chat_id).one_or_none()
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingRepository.get_by_chat_id error_type=%s", type(e).__name__)
            raise DatabaseOperationError(f"Не удалось прочитать подписку пользователя {chat_id}.") from None

    def create_or_update(
        self, chat_id: int, day_of_week: int, time: str, *,
        interval_weeks: int = 1, anchor_date: str | None = None,
        second_day_of_week: int | None = None, second_time: str | None = None,
        operation: str | None = None, commit: bool = True,
    ) -> RecurringBooking:
        """Создает новую или обновляет существующую подписку."""
        schedule = {
            "day_of_week": day_of_week, "time": time,
            "interval_weeks": interval_weeks, "anchor_date": anchor_date,
            "second_day_of_week": second_day_of_week, "second_time": second_time,
        }
        signature = schedule_signature(schedule)
        try:
            ensure_pause_settled(self.session, chat_id, operation=operation)
            client_exists = self.session.query(Client.chat_id).filter_by(
                chat_id=chat_id,
            ).first()
            if client_exists is None:
                raise DatabaseOperationError(
                    f"Нельзя сохранить подписку без профиля пользователя {chat_id}."
                )

            subscription = self.get_by_chat_id(chat_id)
            if not subscription:
                subscription = RecurringBooking(chat_id=chat_id)
            elif schedule_signature(subscription) != signature:
                # У нового расписания не должно оставаться предупреждений и
                # намеренно пропущенных дат от предыдущего правила.
                self.session.query(RecurringBookingNotice).filter_by(
                    subscription_id=subscription.id,
                ).delete(synchronize_session=False)
                self.session.query(RecurringBookingSkip).filter_by(
                    subscription_id=subscription.id,
                ).delete(synchronize_session=False)
                # IDs are reused on schedule changes: invalidate even if a
                # later edit returns to the old weekday/time (ABA protection).
                self.session.query(RecurringPause).filter_by(chat_id=chat_id).delete(synchronize_session=False)

            subscription.day_of_week = day_of_week
            subscription.time = time
            subscription.interval_weeks = interval_weeks
            subscription.anchor_date = anchor_date
            subscription.second_day_of_week = second_day_of_week
            subscription.second_time = second_time

            self.session.add(subscription)
            if commit:
                self.session.commit()
            else:
                self.session.flush()
            return subscription
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingRepository.create_or_update error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError(f"Не удалось сохранить подписку пользователя {chat_id}.") from None

    def delete_orphans(self) -> list[tuple[int, int]]:
        """Атомарно удаляет правила и служебные данные без профиля клиента."""
        try:
            orphan_rows = self.session.query(
                RecurringBooking.id,
                RecurringBooking.chat_id,
            ).outerjoin(
                Client,
                RecurringBooking.chat_id == Client.chat_id,
            ).filter(
                Client.chat_id.is_(None),
                ~RecurringBooking.chat_id.in_(pending_operation_chat_ids()),
            ).all()
            orphan_ids = [row[0] for row in orphan_rows]
            if not orphan_ids:
                return []

            self.session.query(RecurringBookingNotice).filter(
                RecurringBookingNotice.subscription_id.in_(orphan_ids)
            ).delete(synchronize_session=False)
            self.session.query(RecurringBookingSkip).filter(
                RecurringBookingSkip.subscription_id.in_(orphan_ids)
            ).delete(synchronize_session=False)
            self.session.query(RecurringPause).filter(
                RecurringPause.rule_id.in_(orphan_ids)
            ).delete(synchronize_session=False)
            self.session.query(RecurringBooking).filter(
                RecurringBooking.id.in_(orphan_ids)
            ).delete(synchronize_session=False)
            self.session.commit()
            return [(int(row[0]), int(row[1])) for row in orphan_rows]
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingRepository.delete_orphans error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError(
                "Не удалось удалить осиротевшие регулярные правила."
            ) from None

    def delete_by_chat_id(self, chat_id: int, *, operation: str | None = None, commit: bool = True) -> bool:
        """Атомарно удаляет подписку пользователя и связанные уведомления."""
        try:
            ensure_pause_settled(self.session, chat_id, operation=operation)
            subscription_ids = [
                row[0]
                for row in self.session.query(RecurringBooking.id).filter_by(chat_id=chat_id).all()
            ]
            if not subscription_ids:
                return False

            self.session.query(RecurringBookingNotice).filter(
                RecurringBookingNotice.subscription_id.in_(subscription_ids)
            ).delete(synchronize_session=False)
            self.session.query(RecurringBookingSkip).filter(
                RecurringBookingSkip.subscription_id.in_(subscription_ids)
            ).delete(synchronize_session=False)
            self.session.query(RecurringPause).filter_by(chat_id=chat_id).delete(synchronize_session=False)
            deleted_count = self.session.query(RecurringBooking).filter_by(chat_id=chat_id).delete(
                synchronize_session=False
            )
            if commit:
                self.session.commit()
            else:
                self.session.flush()
            return deleted_count > 0
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingRepository.delete_by_chat_id error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError(f"Не удалось удалить подписку пользователя {chat_id}.") from None


class RecurringBookingSkipRepository:
    """Хранит намеренно отменённые даты регулярного правила."""

    def __init__(self, session):
        self.session = session

    def mark_skipped(self, subscription_id: int, target_date: str) -> bool:
        """Идемпотентно сохраняет пропуск даты."""
        try:
            existing = self.session.query(RecurringBookingSkip).filter_by(
                subscription_id=subscription_id,
                target_date=target_date,
            ).one_or_none()
            if existing is not None:
                return False
            self.session.add(RecurringBookingSkip(
                subscription_id=subscription_id,
                target_date=target_date,
            ))
            self.session.commit()
            return True
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingSkipRepository.mark_skipped error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError(
                "Не удалось сохранить пропуск регулярной записи."
            ) from None

    def get_dates(
            self,
            subscription_id: int,
            start_date: str,
            end_date: str,
    ) -> set[str]:
        """Возвращает пропущенные ISO-даты внутри рабочего горизонта."""
        try:
            rows = self.session.query(RecurringBookingSkip.target_date).filter(
                RecurringBookingSkip.subscription_id == subscription_id,
                RecurringBookingSkip.target_date >= start_date,
                RecurringBookingSkip.target_date <= end_date,
            ).all()
            return {row[0] for row in rows}
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingSkipRepository.get_dates error_type=%s", type(e).__name__)
            raise DatabaseOperationError(
                "Не удалось прочитать пропуски регулярной записи."
            ) from None

    def is_skipped(self, subscription_id: int, target_date: str) -> bool:
        """Проверяет наличие одного пропуска."""
        try:
            return self.session.query(RecurringBookingSkip).filter_by(
                subscription_id=subscription_id,
                target_date=target_date,
            ).one_or_none() is not None
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingSkipRepository.is_skipped error_type=%s", type(e).__name__)
            raise DatabaseOperationError(
                "Не удалось проверить пропуск регулярной записи."
            ) from None


class SentReminderRepository:
    """Репозиторий для защиты от повторной отправки одного напоминания."""

    def __init__(self, session):
        self.session = session

    def was_sent(self, event_id: str, chat_id: int, reminder_hours: int | float) -> bool:
        try:
            return self.session.query(SentReminder).filter_by(
                event_id=event_id,
                chat_id=chat_id,
                reminder_hours=reminder_hours
            ).first() is not None
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=SentReminderRepository.was_sent error_type=%s", type(e).__name__)
            raise DatabaseOperationError(f"Не удалось проверить напоминание события {event_id}.") from None

    def get_sent_keys(self, event_ids: Iterable[str]) -> set[tuple[str, int, int | float]]:
        """Возвращает уже отправленные напоминания только для нужных событий."""
        normalized_event_ids = {event_id for event_id in event_ids if event_id}
        if not normalized_event_ids:
            return set()
        try:
            rows = self.session.query(
                SentReminder.event_id,
                SentReminder.chat_id,
                SentReminder.reminder_hours,
            ).filter(SentReminder.event_id.in_(normalized_event_ids)).all()
            return set(rows)
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=SentReminderRepository.get_sent_keys error_type=%s", type(e).__name__)
            raise DatabaseOperationError("Не удалось проверить отправленные напоминания.") from None

    def get_receipts(self, event_ids: Iterable[str]) -> dict[tuple[str, int, int | float], str | None]:
        """Read bounded receipt batches, retaining legacy unknown occurrence starts."""
        identities = sorted({event_id for event_id in event_ids if event_id})
        result = {}
        try:
            for offset in range(0, len(identities), 400):
                rows = self.session.query(
                    SentReminder.event_id, SentReminder.chat_id, SentReminder.reminder_hours,
                    SentReminder.occurrence_start,
                ).filter(SentReminder.event_id.in_(identities[offset:offset + 400])).all()
                result.update({(row[0], row[1], row[2]): row[3] for row in rows})
            return result
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось проверить отправленные напоминания.") from None

    def bind_legacy_receipt(self, event_id, chat_id, reminder_hours, occurrence_start):
        """First observed time establishes a baseline, never resends old receipts."""
        try:
            self.session.query(SentReminder).filter_by(
                event_id=event_id, chat_id=chat_id, reminder_hours=reminder_hours,
                occurrence_start=None,
            ).update({"occurrence_start": occurrence_start}, synchronize_session=False)
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            raise DatabaseOperationError("Не удалось проверить время отправленного напоминания.") from None

    def mark_sent(self, event_id: str, chat_id: int, reminder_hours: int | float, *,
                  occurrence_start: str | None = None) -> bool:
        try:
            # A Telegram request can finish after profile deletion. One SQL
            # statement must not recreate client metadata if that profile left.
            # Legacy callers retain their strict duplicate semantics. The sender
            # replaces only a receipt for a different, explicitly observed start.
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert
            statement = (sqlite_insert(SentReminder) if occurrence_start is not None else insert(SentReminder)).from_select(
                ["event_id", "chat_id", "reminder_hours", "occurrence_start"],
                select(literal(event_id), literal(chat_id), literal(reminder_hours), literal(occurrence_start)).where(
                    select(Client.chat_id).where(Client.chat_id == chat_id).exists(),
                ),
            )
            if occurrence_start is not None:
                statement = statement.on_conflict_do_update(
                    index_elements=["event_id", "chat_id", "reminder_hours"],
                    set_={"occurrence_start": occurrence_start, "sent_at": dt.datetime.now(dt.timezone.utc)},
                    where=(SentReminder.occurrence_start.is_(None)
                           | (SentReminder.occurrence_start != occurrence_start)),
                )
            result = self.session.execute(statement)
            self.session.commit()
            return bool(result.rowcount)
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=SentReminderRepository.mark_sent error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError(f"Не удалось сохранить напоминание события {event_id}.") from None

    def delete_by_chat_id(self, chat_id: int) -> int:
        try:
            deleted_count = self.session.query(SentReminder).filter_by(chat_id=chat_id).delete(
                synchronize_session=False
            )
            self.session.commit()
            return deleted_count
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=SentReminderRepository.delete_by_chat_id error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError(f"Не удалось удалить напоминания пользователя {chat_id}.") from None


class RecurringBookingNoticeRepository:
    """Не допускает повторных ежедневных уведомлений об одной и той же дате."""

    def __init__(self, session):
        self.session = session

    def was_notified(self, subscription_id: int, target_date: str) -> bool:
        try:
            return self.session.query(RecurringBookingNotice).filter_by(
                subscription_id=subscription_id,
                target_date=target_date,
            ).first() is not None
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingNoticeRepository.was_notified error_type=%s", type(e).__name__)
            raise DatabaseOperationError("Не удалось проверить уведомление регулярной записи.") from None

    def mark_notified(self, subscription_id: int, target_date: str, reason: str) -> bool:
        try:
            self.session.add(RecurringBookingNotice(
                subscription_id=subscription_id,
                target_date=target_date,
                reason=reason,
            ))
            self.session.commit()
            return True
        except SQLAlchemyError as e:
            logger.error("database_operation_failed operation=RecurringBookingNoticeRepository.mark_notified error_type=%s", type(e).__name__)
            self.session.rollback()
            raise DatabaseOperationError("Не удалось сохранить уведомление регулярной записи.") from None
