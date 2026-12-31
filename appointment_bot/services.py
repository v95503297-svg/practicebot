import asyncio
import logging
import datetime
import hashlib
import json
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable, Dict, Any, Optional, Sequence
from telegram.error import TelegramError
from sqlalchemy.exc import SQLAlchemyError

from . import booking_policy
from . import google_calendar_services as gc_services
from .calendar_colors import BOOKING_COLOR_ID, FREE_COLOR_PROPERTY, remember_free_color, restored_color
from .calendar_event_types import appointment_source, event_interval
from .config import BOOKING_LEAD_TIME_HOURS, DEFAULT_TIMEZONE, settings, MAX_ACTIVE_BOOKINGS

if TYPE_CHECKING:
    from .notifications import NotificationService

logger = logging.getLogger(__name__)


MAX_CANCELLATION_REASON_LENGTH = 500


def _future_cancellation_interval(event):
    """A confirmation may outlive its meeting; check the live event, not the UI."""
    interval = event_interval(event.get("start"), event.get("end"))
    if (event.get("status") == "cancelled" or interval is None
            or interval[0] <= datetime.datetime.now(DEFAULT_TIMEZONE)):
        raise gc_services.CalendarConflictError(
            "Встреча уже началась, завершилась или её время изменилось. "
            "Отменить можно только будущую встречу."
        )
    return interval


def _validate_booking_time(start_obj, end_obj, *, booked_by_admin=None):
    """Recheck the live clock after lock, Calendar and OAuth waits."""
    interval = event_interval(start_obj, end_obj)
    now = datetime.datetime.now(DEFAULT_TIMEZONE)
    if (interval is None or interval[0] <= now
            or (booked_by_admin is None
                and interval[0] < now + datetime.timedelta(hours=BOOKING_LEAD_TIME_HOURS))):
        raise gc_services.CalendarConflictError("Это время уже недоступно. Выберите другой слот.")


def normalize_cancellation_reason(value: str | None) -> str | None:
    """Validate optional client text before changing Calendar; never truncate it."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Cancellation reason must be text.")
    reason = " ".join(value.split())
    if len(reason) > MAX_CANCELLATION_REASON_LENGTH:
        raise ValueError("Cancellation reason is too long.")
    if any(ord(char) < 32 or 0x7F <= ord(char) <= 0x9F or 0xD800 <= ord(char) <= 0xDFFF for char in reason):
        raise ValueError("Cancellation reason contains unsupported characters.")
    return reason or None


class AppointmentNotFoundError(RuntimeError):
    """Запись больше не существует."""


class AppointmentOwnershipError(RuntimeError):
    """Запись не принадлежит пользователю, запросившему отмену."""


class BookingLimitReachedError(RuntimeError):
    """Пользователь достиг лимита активных записей в момент бронирования."""


@dataclass(frozen=True)
class BulkCancellationResult:
    """Итог независимой обработки нескольких записей."""

    requested: int
    cancelled: int
    already_absent: int
    failed: int
    notification_keys: tuple[str, ...] = ()
    client_notification_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class BookingResult:
    booked: bool
    notification_key: str | None = None
    client_notification_key: str | None = None

    def __bool__(self):
        return self.booked


@dataclass(frozen=True)
class CancellationResult:
    """Результат отмены с происхождением освобождённого слота."""

    cancelled: bool
    target_date: str | None = None
    target_time: str | None = None
    recurring_subscription_id: int | None = None
    notification_key: str | None = None
    client_notification_key: str | None = None
    skip_recorded: bool = False

    def __bool__(self) -> bool:
        return self.cancelled


class BookingService:
    """
    Сервис для управления бизнес-логикой записей на сессии.
    """

    def __init__(self, notifications: "NotificationService | None" = None, *, db=None):
        self.notifications = notifications
        self.db = db if db is not None else getattr(notifications, "db", None)
        self._user_operation_locks: dict[int, asyncio.Lock] = {}
        self._appointment_change_observers: dict[object, set[int]] = {}
        from .therapist_absences import TherapistAbsenceService
        self.absences = TherapistAbsenceService(self.db) if self.db is not None else None

    @staticmethod
    def _operation_notification_key(operation: str, event_id: str, etag: str, recipient=None) -> str:
        recipient = settings.NOTIFY_USER_ID if recipient is None else recipient
        identity = json.dumps([event_id, etag, recipient], ensure_ascii=True)
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return f"{operation}:{digest}"

    @classmethod
    def booking_notification_key(cls, slot_info: Dict[str, Any]) -> str:
        return cls._operation_notification_key("booking:admin", slot_info["event_id"], slot_info["etag"])

    @classmethod
    def booking_client_notification_key(cls, slot_info: Dict[str, Any]) -> str:
        # One confirmed event version has only one owner; no handler state is
        # needed to acknowledge its client message after editing the confirmation.
        return cls._operation_notification_key(
            "booking:client", slot_info["event_id"], slot_info["etag"], recipient="client",
        )

    @classmethod
    def cancellation_notification_key(cls, event_id: str, etag: str) -> str:
        return cls._operation_notification_key("cancellation:admin", event_id, etag)

    @classmethod
    def cancellation_client_notification_key(cls, event_id: str, etag: str) -> str:
        return cls._operation_notification_key("cancellation:client", event_id, etag, recipient="client")

    @staticmethod
    def _booking_notification_text(chat_id, user_name, telegram_contact, slot_info):
        start_dt = datetime.datetime.fromisoformat(slot_info["start_obj"]["dateTime"])
        if start_dt.tzinfo is None:
            start_dt = DEFAULT_TIMEZONE.localize(start_dt)
        start_dt = start_dt.astimezone(DEFAULT_TIMEZONE)
        text = (
            f"📌 Новая запись: {user_name} (chat_id: {chat_id}) "
            f"записался на {start_dt.strftime('%d-%m-%Y')} в {start_dt.strftime('%H:%M')}."
        )
        if telegram_contact:
            text += f"\nTelegram: {telegram_contact}"
        return text

    def _enqueue_notification(
            self, operation, key, chat_id, text, *, recipient_id=None, reply_markup=None,
            session=None,
    ) -> str | None:
        recipient_id = settings.NOTIFY_USER_ID if recipient_id is None else recipient_id
        if self.notifications is None or not recipient_id:
            return None
        try:
            self.notifications.enqueue(
                key, recipient_id, text, subject_id=chat_id, reply_markup=reply_markup,
                **({"session": session} if session is not None else {}),
            )
            return key
        except Exception as error:
            if session is not None:
                raise  # Durable operations commit their journal and outbox together.
            # Calendar already confirmed the operation. A local queue failure
            # must not invite repeating that Calendar write or leak message data.
            logger.error(
                "notification_enqueue_failed operation=%s error_type=%s",
                operation, type(error).__name__,
            )
            return None

    def _enqueue_client_booking_notification(self, chat_id, slot_info, *, booked_by_admin=None, recurring=False):
        if self.notifications is None:
            return None
        try:
            from . import bot_keyboards
            from .booking_presentation import booking_timezone_label, format_booking_date

            start = datetime.datetime.fromisoformat(slot_info["start_obj"]["dateTime"])
            if start.tzinfo is None:
                start = DEFAULT_TIMEZONE.localize(start)
            start = start.astimezone(DEFAULT_TIMEZONE)
            heading = (
                "✅ Вы записаны на сессию.\n\n"
                if booked_by_admin is not None else "✅ Операция подтверждена: запись была создана.\n\n"
            )
            if recurring:
                heading = "✅ Создана регулярная запись\n\n"
            text = (
                heading +
                f"📅 {format_booking_date(start.date().isoformat(), relative=False)}\n"
                f"🕒 {start.strftime('%H:%M')}\n\n"
                + booking_timezone_label() + "\n\n"
                + "Это уведомление могло прийти с задержкой. Если вы позже перенесли "
                "или отменили встречу, проверьте актуальные встречи в разделе «Мои записи»."
            )
            return self._enqueue_notification(
                "booking", self.booking_client_notification_key(slot_info), chat_id, text,
                recipient_id=chat_id, reply_markup=bot_keyboards.main_menu_keyboard(chat_id),
            )
        except Exception as error:
            logger.error(
                "notification_enqueue_failed operation=booking error_type=%s",
                type(error).__name__,
            )
            return None

    def _enqueue_booking_notification(self, chat_id, user_name, telegram_contact, slot_info, *, confirmed=False):
        if not confirmed and (self.notifications is None or not settings.NOTIFY_USER_ID):
            return None
        try:
            text = self._booking_notification_text(chat_id, user_name, telegram_contact, slot_info)
            if confirmed and self.db is not None:
                from .first_booking import enqueue_confirmed_booking
                return enqueue_confirmed_booking(
                    self.db, self.notifications, chat_id, self.booking_notification_key(slot_info), text,
                    settings.NOTIFY_USER_ID,
                    history_identity=f"{slot_info['event_id']}:{slot_info['etag']}",
                )
            # The delivery fallback must not claim a first booking. enqueue is
            # first-message-wins and preserves an already persisted button.
            return self._enqueue_notification(
                "booking", self.booking_notification_key(slot_info), chat_id, text,
            )
        except Exception as error:
            logger.error(
                "notification_enqueue_failed operation=booking error_type=%s",
                type(error).__name__,
            )
            return None

    @staticmethod
    def _cancellation_notification_text(chat_id, user_name, appointment_details, cancellation_reason=None):
        # Names normally have a much lower limit, but Calendar can be edited
        # externally. Keep even those values plus 500 emoji below Telegram's
        # 4096 UTF-16-unit limit without truncating the client's reason.
        user_name = str(user_name or "Неизвестный")[:200]
        appointment_details = str(appointment_details)[:1000]
        text = f"❌ Клиент {user_name} (chat_id: {chat_id}) отменил запись на {appointment_details}."
        reason = normalize_cancellation_reason(cancellation_reason)
        if reason is not None:
            text += f"\nПричина отмены (со слов клиента): {reason}"
        else:
            text += "\nПричина не указана."
        # Sent as plain text by the outbox (no Markdown/HTML parse mode).
        return text

    def _enqueue_cancellation_notification(
            self, chat_id, event, target_date, target_time, *, cancellation_reason=None,
            cancelled_by_admin=None, session=None,
    ):
        if self.notifications is None or not settings.NOTIFY_USER_ID:
            return None
        try:
            summary = event.get("summary", "")
            prefix = "Клиент записан ("
            user_name = (
                summary[len(prefix):-1]
                if summary.startswith(prefix) and summary.endswith(")") else "Неизвестный"
            )
            details = (
                f"{datetime.date.fromisoformat(target_date).strftime('%d-%m-%Y')} в {target_time}"
                if target_date and target_time else "выбранное время"
            )
            text = (f"❌ Терапевт отменил встречу клиента {user_name} (ID: {chat_id}) на {details}."
                    if cancelled_by_admin is not None else
                    self._cancellation_notification_text(chat_id, user_name, details, cancellation_reason))
            return self._enqueue_notification(
                "cancellation", self.cancellation_notification_key(event["id"], event["etag"]), chat_id,
                text,
                **({"session": session} if session is not None else {}),
            )
        except Exception as error:
            if session is not None:
                raise
            logger.error(
                "notification_enqueue_failed operation=cancellation error_type=%s",
                type(error).__name__,
            )
            return None

    def _enqueue_client_cancellation_notification(self, chat_id, event, target_date, target_time, *, cancelled_by_admin=None, session=None):
        if self.notifications is None:
            return None
        try:
            from . import bot_keyboards
            from .booking_presentation import booking_timezone_label, format_booking_date

            details = (
                f"{format_booking_date(target_date, relative=False)} · {target_time}"
                if target_date and target_time else "выбранное время"
            )
            heading = (f"Ваша встреча на {details} отменена терапевтом.\n\n" if cancelled_by_admin is not None
                       else f"✅ Операция подтверждена: запись на {details} была отменена.\n\n")
            return self._enqueue_notification(
                "cancellation", self.cancellation_client_notification_key(event["id"], event["etag"]), chat_id,
                heading +
                (booking_timezone_label() + "\n\n" if target_date and target_time else "") +
                "Это уведомление могло прийти с задержкой. Если вы позже записались снова, "
                "проверьте актуальные встречи в разделе «Мои записи».",
                recipient_id=chat_id, reply_markup=bot_keyboards.main_menu_keyboard(chat_id),
                **({"session": session} if session is not None else {}),
            )
        except Exception as error:
            if session is not None:
                raise
            logger.error(
                "notification_enqueue_failed operation=cancellation error_type=%s",
                type(error).__name__,
            )
            return None

    async def _deliver_notification(self, bot, key):
        if self.notifications is None or key is None:
            return
        try:
            await self.notifications.deliver(bot, key=key)
        except Exception as error:
            logger.error("notification_delivery_failed error_type=%s", type(error).__name__)

    def _get_user_operation_lock(self, chat_id: int) -> asyncio.Lock:
        """Возвращает общую внутрипроцессную блокировку операций пользователя."""
        lock = self._user_operation_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_operation_locks[chat_id] = lock
        return lock

    @contextmanager
    def watch_appointment_changes(self):
        """Track invalidated clients only while a reminder batch is in flight."""
        token, changed = object(), set()
        self._appointment_change_observers[token] = changed
        try:
            yield changed
        finally:
            self._appointment_change_observers.pop(token, None)

    def _invalidate_appointment_batches(self, chat_id: int):
        for changed in self._appointment_change_observers.values():
            changed.add(chat_id)

    def _reset_booking_reminders(self, event_id: str, chat_id: int):
        """A confirmed new booking starts a new reminder cycle for this client."""
        if self.db is None:
            return
        from .database_models import SentReminder
        try:
            with self.db.get_session() as session:
                session.query(SentReminder).filter_by(event_id=event_id, chat_id=chat_id).delete(
                    synchronize_session=False,
                )
                session.commit()
        except SQLAlchemyError as error:
            # Calendar already confirmed the booking. Do not report a failed
            # booking or invite a second Calendar write after a local DB error.
            logger.error("booking_reminders_reset_failed error_type=%s", type(error).__name__)

    async def check_booking_limit(
            self,
            chat_id: int,
            active_appointments: Optional[Sequence[Dict[str, Any]]] = None,
            *, self_service: bool = True, verify: bool = False,
    ) -> bool:
        """
        Проверяет, не превысил ли пользователь лимит активных записей.
        Возвращает True, если лимит достигнут, иначе False.
        """
        if active_appointments is None:
            active_appointments = await gc_services.get_raw_user_appointments(chat_id)
        if len(active_appointments) >= MAX_ACTIVE_BOOKINGS:
            logger.info(f"Пользователь {chat_id} достиг лимита записей ({MAX_ACTIVE_BOOKINGS}).")
            return True
        if self_service and active_appointments:
            if self.db is None:
                return True  # Without history there is no evidence for a higher limit.
            from . import meeting_history
            proof = await meeting_history.completed_session(self.db, chat_id, verify=verify)
            if verify and proof:
                with self.db.get_session() as session:
                    return not meeting_history.still_completed(session, chat_id, proof)
            return not proof
        return False

    async def book_appointment(
            self,
            chat_id: int,
            user_name: str,
            telegram_contact: Optional[str],
            slot_info: Dict[str, Any],
            recurring_subscription_id: int | None = None,
    ) -> bool:
        """
        Атомарно превращает свободный слот в запись клиента.
        """
        async with self._get_user_operation_lock(chat_id):
            return bool(await self._book_appointment_unlocked(
                chat_id, user_name, telegram_contact, slot_info, recurring_subscription_id,
            ))

    async def _book_appointment_unlocked(
            self, chat_id, user_name, telegram_contact, slot_info,
            recurring_subscription_id=None, *, booked_by_admin=None,
            active_appointments=None, validate_before_write=None,
    ) -> BookingResult:
        """Shared Calendar write; caller already owns the client operation lock."""
        self._ensure_booking_operation_settled(chat_id)
        event_id = slot_info.get('event_id')
        expected_etag = slot_info.get('etag')
        start_obj = slot_info.get('start_obj')
        end_obj = slot_info.get('end_obj')
        if not all([event_id, expected_etag, start_obj, end_obj]):
            raise gc_services.CalendarConflictError(
                "Данные свободного слота устарели. Обновите список и попробуйте снова."
            )

        # The same client lock protects this read/check from concurrent booking.
        self_service = booked_by_admin is None and recurring_subscription_id is None
        if self_service and self.db is not None:
            with self.db.get_session() as session:
                booking_policy.check_client_changes(session, chat_id)
        if await self.check_booking_limit(chat_id, active_appointments, self_service=self_service, verify=True):
            raise BookingLimitReachedError("Достигнут лимит активных записей.")
        event_description = f"Имя клиента: {user_name}\nTelegram: {telegram_contact or 'не указан'}"
        private_properties = {
            'telegram_chat_id': str(chat_id), 'booking_origin': 'manual',
            FREE_COLOR_PROPERTY: remember_free_color(slot_info.get('color_id')),
        }
        if recurring_subscription_id is not None:
            private_properties.update({
                'booking_origin': 'recurring', 'recurring_subscription_id': str(recurring_subscription_id),
            })
        if booked_by_admin is not None:
            private_properties['booked_by_admin'] = str(booked_by_admin)
        event_body = {
            'summary': f'Клиент записан ({user_name})', 'colorId': BOOKING_COLOR_ID,
            'description': event_description, 'start': start_obj, 'end': end_obj,
            'extendedProperties': {'private': private_properties},
        }

        def validate():
            self._ensure_booking_operation_settled(chat_id)
            _validate_booking_time(start_obj, end_obj, booked_by_admin=booked_by_admin)
            if validate_before_write is not None:
                validate_before_write()
            if self.absences is not None:
                self.absences.ensure_available(start_obj, end_obj)

        async with self.absences.operation_lock if self.absences is not None else nullcontext():
            validate()
            history_operation = None
            if self.db is not None:
                from . import meeting_history
                await meeting_history.reconcile_pending_event(self.db, event_id)
                history_operation = hashlib.sha256(
                    f"booked:{chat_id}:{event_id}:{expected_etag}".encode()
                ).hexdigest()
                history_operation = await meeting_history.prepare_standalone(
                    self.db, history_operation, chat_id, "booked",
                    after={**event_body, "id": event_id, "etag": expected_etag},
                    actor="therapist" if booked_by_admin is not None else "system" if recurring_subscription_id is not None else "client",
                    actor_id=booked_by_admin if booked_by_admin is not None else chat_id,
                    recurring=recurring_subscription_id is not None,
                )
                private_properties["meeting_history_operation"] = history_operation
            await gc_services.update_event(event_id, event_body, expected_etag, before_write=validate)
        if history_operation is not None:
            # A confirmed Calendar write must never be repeated because SQLite
            # failed afterwards. Its marker permits a later read-only repair.
            meeting_history.finish_safely(self.db, history_operation)
        self._invalidate_appointment_batches(chat_id)
        self._reset_booking_reminders(event_id, chat_id)
        # Persist before returning to a handler that may never get to its send
        # step. Calendar and SQLite still have no shared transaction.
        from .appointment_history import record_safely
        record_safely(self.db, chat_id, "booked", f"{event_id}:{expected_etag}",
                      event_id=event_id, new_start=start_obj.get("dateTime"))
        notification_key = self._enqueue_booking_notification(chat_id, user_name, telegram_contact, slot_info, confirmed=True)
        options = {"booked_by_admin": booked_by_admin} if booked_by_admin is not None else {}
        if recurring_subscription_id is not None:
            options["recurring"] = True
        client_key = self._enqueue_client_booking_notification(chat_id, slot_info, **options)
        logger.info(f"Пользователь {chat_id} успешно записан на сессию.")
        return BookingResult(True, notification_key, client_key)

    async def cancel_appointment(
            self, event_id: str, chat_id: int, *, expected_etag: str | None = None,
            cancellation_reason: str | None = None,
    ) -> bool:
        """
        Атомарно превращает запись пользователя обратно в свободный слот.
        """
        return bool(await self.cancel_appointment_with_details(
            event_id, chat_id, expected_etag=expected_etag,
            **({"cancellation_reason": cancellation_reason} if cancellation_reason is not None else {}),
        ))

    async def cancel_appointment_with_details(
            self,
            event_id: str,
            chat_id: int,
            *, expected_etag: str | None = None,
            cancellation_reason: str | None = None,
    ) -> CancellationResult:
        """Отменяет запись и возвращает данные её регулярного происхождения."""
        async with self._get_user_operation_lock(chat_id):
            return await self._cancel_appointment_unlocked(
                event_id, chat_id, expected_etag=expected_etag,
                **({"cancellation_reason": cancellation_reason} if cancellation_reason is not None else {}),
            )

    async def _cancel_appointment_unlocked(
            self,
            event_id: str,
            chat_id: int,
            *, expected_etag: str | None = None,
            cancellation_reason: str | None = None,
            validate_before_write=None, cancelled_by_admin=None,
    ) -> CancellationResult:
        """Отменяет одну запись внутри уже выбранной блокировки пользователя."""
        self._ensure_booking_operation_settled(chat_id)
        cancellation_reason = normalize_cancellation_reason(cancellation_reason)
        if cancelled_by_admin is not None and (type(cancelled_by_admin) is not int or cancelled_by_admin not in settings.ADMIN_IDS):
            raise AppointmentOwnershipError("Отмена от имени терапевта доступна только администратору.")
        original_event = await gc_services.get_event(event_id)
        if not original_event:
            raise AppointmentNotFoundError("Запись уже удалена или не существует.")

        properties = original_event.get("extendedProperties") or {}
        owner_properties = properties.get("private", {}) if isinstance(properties, dict) else {}
        owner_chat_id = owner_properties.get("telegram_chat_id") if isinstance(owner_properties, dict) else None
        if str(owner_chat_id) != str(chat_id):
            # A delayed cancellation may have released the slot after recovery
            # settled its intent. Preserve that exact proof before rejecting a
            # stale retry; this reconciles history only and never repeats a PUT.
            if self.db is not None and isinstance(owner_properties, dict) and owner_properties.get("meeting_history_operation"):
                from . import meeting_history
                meeting_history.reconcile_event(self.db, chat_id, original_event)
            logger.warning(f"Отклонена попытка отмены чужого события пользователем {chat_id}.")
            raise AppointmentOwnershipError("Эта запись принадлежит другому пользователю.")

        current_etag = original_event.get('etag')
        if not current_etag:
            raise gc_services.CalendarConflictError("У записи отсутствует ETag.")
        if expected_etag is not None and expected_etag != current_etag:
            raise gc_services.CalendarConflictError("Запись изменилась после открытия подтверждения отмены.")
        live_interval = _future_cancellation_interval(original_event)
        if cancelled_by_admin is not None and appointment_source(original_event.get("summary")) != "bot":
            raise gc_services.CalendarConflictError("Выберите ещё не начавшуюся встречу клиента, созданную ботом.")

        recurring_subscription_id = None
        target_date = live_interval[0].date().isoformat()
        target_time = live_interval[0].strftime('%H:%M')

        private_properties = (
            original_event.get('extendedProperties', {}).get('private', {})
        )
        if private_properties.get('booking_origin') == 'recurring':
            try:
                recurring_subscription_id = int(
                    private_properties.get('recurring_subscription_id')
                )
            except (TypeError, ValueError):
                logger.warning(
                    "У регулярной записи %s повреждены служебные метки.",
                    event_id,
                )
                recurring_subscription_id = None

        free_event_body = {
            'summary': settings.FREE_SLOT_SUMMARY,
            'start': original_event['start'],
            'end': original_event['end'],
            **restored_color(original_event),
        }
        if validate_before_write is not None:
            validate_before_write()
        if self.db is not None:
            from .recurring_cancellation import RecurringCancellationService
            durable = await RecurringCancellationService(self.db, self).start_if_recurring(
                chat_id, original_event, free_event_body, recurring_subscription_id,
                cancellation_reason=cancellation_reason, cancelled_by_admin=cancelled_by_admin,
            )
            if durable is not None:
                return durable
        def validate_cancellation():
            self._ensure_booking_operation_settled(chat_id)
            _future_cancellation_interval(original_event)
            if validate_before_write is not None:
                validate_before_write()

        validate_cancellation()
        history_operation = None
        if self.db is not None:
            from . import meeting_history
            history_operation = hashlib.sha256(
                f"cancelled:{chat_id}:{event_id}:{current_etag}".encode()
            ).hexdigest()
            history_operation = await meeting_history.prepare_standalone(
                self.db, history_operation, chat_id, "cancelled", before=original_event,
                actor="therapist" if cancelled_by_admin is not None else "client",
                actor_id=cancelled_by_admin if cancelled_by_admin is not None else chat_id,
                reason=cancellation_reason,
            )
            free_event_body["extendedProperties"] = {"private": {
                "meeting_history_operation": history_operation,
            }}
        await gc_services.update_event(
            event_id, free_event_body, current_etag,
            before_write=validate_cancellation,
        )
        # No await between the confirmed Calendar cancellation and invalidation.
        # Single, bulk and administrative cancellations share this write path.
        self._invalidate_appointment_batches(chat_id)
        if history_operation is not None:
            meeting_history.finish_safely(self.db, history_operation)
        from .appointment_history import record_safely
        record_safely(self.db, chat_id, "cancelled", f"{event_id}:{current_etag}",
                      event_id=event_id, old_start=original_event["start"].get("dateTime"))
        actor_options = {"cancelled_by_admin": cancelled_by_admin} if cancelled_by_admin is not None else {}
        notification_key = self._enqueue_cancellation_notification(
            chat_id, original_event, target_date, target_time,
            cancellation_reason=cancellation_reason,
            **actor_options,
        )
        client_notification_key = self._enqueue_client_cancellation_notification(
            chat_id, original_event, target_date, target_time,
            **actor_options,
        )
        logger.info(f"Запись {event_id} успешно отменена, слот снова свободен.")
        return CancellationResult(
            cancelled=True,
            target_date=target_date,
            target_time=target_time,
            recurring_subscription_id=recurring_subscription_id,
            notification_key=notification_key,
            client_notification_key=client_notification_key,
        )

    def _ensure_booking_operation_settled(self, chat_id):
        if self.db is not None:
            from .repositories import DatabaseOperationError, has_pending_booking_operation
            with self.db.get_session() as session:
                if has_pending_booking_operation(session, chat_id):
                    raise DatabaseOperationError("Сначала дождитесь проверки предыдущего изменения записи.")

    async def cancel_appointments(
            self,
            event_ids: Sequence[str],
            chat_id: int,
            *, cancellation_reason: str | None = None,
    ) -> BulkCancellationResult:
        """Независимо отменяет активные записи и возвращает сводный результат."""
        cancellation_reason = normalize_cancellation_reason(cancellation_reason)
        unique_event_ids = list(dict.fromkeys(
            event_id for event_id in event_ids if event_id
        ))
        cancelled = 0
        already_absent = 0
        failed = 0
        notification_keys = []
        client_notification_keys = []

        async with self._get_user_operation_lock(chat_id):
            for event_id in unique_event_ids:
                try:
                    result = await self._cancel_appointment_unlocked(
                        event_id, chat_id,
                        **({"cancellation_reason": cancellation_reason} if cancellation_reason is not None else {}),
                    )
                    if result:
                        cancelled += 1
                        if isinstance(result, CancellationResult) and result.notification_key is not None:
                            notification_keys.append(result.notification_key)
                        if isinstance(result, CancellationResult) and result.client_notification_key is not None:
                            client_notification_keys.append(result.client_notification_key)
                    else:
                        failed += 1
                except AppointmentNotFoundError:
                    already_absent += 1
                except (AppointmentOwnershipError, gc_services.CalendarServiceError) as error:
                    failed += 1
                    logger.warning(
                        "Не удалось массово отменить запись %s пользователя %s: %s",
                        event_id,
                        chat_id,
                        error,
                    )

        return BulkCancellationResult(
            requested=len(unique_event_ids),
            cancelled=cancelled,
            already_absent=already_absent,
            failed=failed,
            notification_keys=tuple(notification_keys),
            client_notification_keys=tuple(client_notification_keys),
        )

    async def cancel_all_user_appointments(self, chat_id: int) -> int:
        """
        Находит и отменяет все будущие и прошедшие записи указанного пользователя.
        Возвращает общее количество отмененных/удаленных записей.
        """
        cancelled_count = 0
        async with self._get_user_operation_lock(chat_id):
            all_appointments = await gc_services.get_all_user_appointments(chat_id)
            now = datetime.datetime.now(datetime.timezone.utc)

            for event in all_appointments:
                event_id = event.get("id")
                start_str = event.get("start", {}).get("dateTime")
                if not event_id or not start_str:
                    continue

                start_dt = datetime.datetime.fromisoformat(start_str)
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=datetime.timezone.utc)

                if start_dt > now:
                    if await self._cancel_appointment_unlocked(event_id, chat_id):
                        cancelled_count += 1
                else:
                    # A filtered Calendar listing is not mutation authority.
                    # Keep this exact owned snapshot protected by If-Match;
                    # missing metadata must never become an unconditional DELETE.
                    properties = event.get("extendedProperties")
                    private = properties.get("private") if isinstance(properties, dict) else None
                    owner = private.get("telegram_chat_id") if isinstance(private, dict) else None
                    etag = event.get("etag")
                    if (not ((type(owner) is int and owner == chat_id)
                             or (isinstance(owner, str) and owner == str(chat_id)))
                            or not isinstance(etag, str) or not etag.strip()):
                        raise gc_services.CalendarConflictError(
                            "Не удалось подтвердить владельца и версию записи. Удаление остановлено."
                        )
                    if await gc_services.delete_event(event_id, etag):
                        cancelled_count += 1

        logger.info(f"Для пользователя {chat_id} удалено/отменено {cancelled_count} записей.")
        return cancelled_count

    async def notify_admin_of_new_booking(
            self,
            bot,
            chat_id: int,
            user_name: str,
            telegram_contact: Optional[str],
            slot_info: Dict[str, Any],
            *,
            send_message: Callable[[int, str], Awaitable[Any]] | None = None,
    ) -> None:
        """Уведомляет администратора; фоновые задачи могут ограничить частоту отправки."""
        if self.notifications is not None:
            key = self._enqueue_booking_notification(chat_id, user_name, telegram_contact, slot_info)
            await self._deliver_notification(bot, key)
            return
        if settings.NOTIFY_USER_ID:
            notification_text = self._booking_notification_text(chat_id, user_name, telegram_contact, slot_info)

            try:
                sender = bot.send_message if send_message is None else send_message
                await sender(settings.NOTIFY_USER_ID, notification_text)
            except TelegramError as e:
                # Сбой административного уведомления не должен превращать уже
                # созданную запись пользователя в видимую ему «ошибку записи».
                logger.error(f"Не удалось уведомить администратора о новой записи: {e}")

    async def notify_admin_of_cancellation(
            self, bot, chat_id: int, user_name: str, appointment_details: str,
            *, notification_key: str | None = None,
            cancellation_reason: str | None = None,
    ):
        """Отправляет уведомление администратору об отмене записи."""
        if self.notifications is not None:
            # Successful cancellations already queued the verified event text.
            # Without an operation key leave delivery to the background worker,
            # rather than sending unrelated clients' pending notifications here.
            await self._deliver_notification(bot, notification_key)
            return
        if settings.NOTIFY_USER_ID:
            try:
                await bot.send_message(
                    settings.NOTIFY_USER_ID,
                    self._cancellation_notification_text(
                        chat_id, user_name, appointment_details, cancellation_reason,
                    ),
                )
            except TelegramError as e:
                logger.error("cancellation_notification_delivery_failed error_type=%s", type(e).__name__)
