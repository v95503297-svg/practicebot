"""Scheduled processing of recurring booking subscriptions."""

import asyncio
import datetime
import logging
import time
import uuid
from dataclasses import dataclass
from functools import partial

from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from . import google_calendar_services as gc_services
from .booking_presentation import booking_timezone_label
from .config import DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD, settings
from .database import Database
from .database_models import PendingRecurringOperation, PendingReschedule, RecurringBooking, RecurringBookingNotice
from .repositories import (
    DatabaseOperationError,
    RecurringBookingCandidate,
    RecurringBookingNoticeRepository,
    RecurringBookingRepository,
    RecurringBookingSkipRepository,
)
from .services import BookingLimitReachedError, BookingService, CancellationResult
from .recurring_pauses import pause_for_date
from .recurrence import iter_occurrences, matches_occurrence, rule_snapshot


logger = logging.getLogger(__name__)


class RecurringSkipPersistenceError(DatabaseOperationError):
    """Запись отменена, но пропуск регулярной даты не удалось сохранить."""


class RecurringRuleChangedError(gc_services.CalendarConflictError):
    """Правило изменилось после показа подтверждения; ничего не меняем."""


@dataclass(frozen=True)
class RecurringRuleDeletionResult:
    """Результат отключения правила и необязательной отмены его записей."""

    rule_deleted: bool
    requested: int = 0
    cancelled: int = 0
    already_absent: int = 0
    failed: int = 0

    def __bool__(self) -> bool:
        return self.rule_deleted


@dataclass(frozen=True)
class RecurringRuleReplacementResult:
    subscription_id: int
    schedule_changed: bool
    cancelled_old_appointments: int
    status: str = "success"
    notification_key: str | None = None


def record_recurring_skip(
        db: Database,
        chat_id: int,
        result: CancellationResult,
) -> bool:
    """Сохраняет пропуск, только если событие относится к текущему правилу."""
    if result.skip_recorded or not result:
        return False
    if not all((
        result.target_date,
        result.target_time,
    )):
        return False

    try:
        target_date = datetime.date.fromisoformat(result.target_date)
    except ValueError:
        return False

    session = db.get_session()
    try:
        subscription = RecurringBookingRepository(session).get_by_chat_id(chat_id)
        if not (
            subscription
            and (
                result.recurring_subscription_id is None
                or subscription.id == result.recurring_subscription_id
            )
            and matches_occurrence(subscription, target_date, result.target_time)
        ):
            logger.info(
                "Отменённое событие пользователя %s не относится к текущему "
                "регулярному правилу; пропуск не сохраняется.",
                chat_id,
            )
            return False
        return RecurringBookingSkipRepository(session).mark_skipped(
            subscription.id,
            result.target_date,
        )
    except DatabaseOperationError as error:
        raise RecurringSkipPersistenceError(
            "Не удалось сохранить отменённую дату регулярной записи."
        ) from error
    finally:
        session.close()


def _event_local_occurrence(event: dict) -> tuple[datetime.date, str] | None:
    """Возвращает дату и время начала записи в часовом поясе бота."""
    start_value = event.get("start", {}).get("dateTime")
    if not start_value:
        return None

    try:
        start_datetime = datetime.datetime.fromisoformat(start_value)
    except (TypeError, ValueError):
        return None

    if start_datetime.tzinfo is None:
        start_datetime = start_datetime.replace(tzinfo=DEFAULT_TIMEZONE)
    local_start = start_datetime.astimezone(DEFAULT_TIMEZONE)
    return local_start.date(), local_start.strftime("%H:%M")


def _event_recurring_subscription_id(event: dict) -> int | None:
    """Читает ID регулярного правила только из автоматического события."""
    private_properties = event.get("extendedProperties", {}).get("private", {})
    if private_properties.get("booking_origin") != "recurring":
        return None
    try:
        return int(private_properties.get("recurring_subscription_id"))
    except (TypeError, ValueError):
        return None


class RecurringBookingScheduler:
    def __init__(self, db: Database, booking_service: BookingService):
        self.db = db
        self.booking_service = booking_service
        from .therapist_absences import TherapistAbsenceService
        self.absences = TherapistAbsenceService(db) if db is not None else None
        if isinstance(booking_service, BookingService) and booking_service.absences is None:
            booking_service.absences = self.absences
        if isinstance(booking_service, BookingService) and booking_service.db is None:
            booking_service.db = db
        from .recurring_replacement import RecurringRuleReplacementService
        self.replacements = RecurringRuleReplacementService(db, booking_service)
        self._processing_lock = asyncio.Lock()
        self._scan_lock = asyncio.Lock()
        self._notification_lock = asyncio.Lock()
        self._next_notification_at = 0.0

    async def _send_notification(self, bot, chat_id: int, text: str):
        """Ограничивает частоту реальных отправок и учитывает паузы Telegram."""
        async with self._notification_lock:
            delay = self._next_notification_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_notification_at = time.monotonic() + 1.0
            try:
                return await bot.send_message(chat_id, text)
            except RetryAfter as error:
                retry_after = error.retry_after
                seconds = (
                    retry_after.total_seconds()
                    if isinstance(retry_after, datetime.timedelta)
                    else float(retry_after)
                )
                self._next_notification_at = max(
                    self._next_notification_at, time.monotonic() + max(0.0, seconds) + 0.1,
                )
                raise

    async def delete_subscription(
            self,
            chat_id: int,
            cancel_future_appointments: bool = False,
    ) -> RecurringRuleDeletionResult:
        """Отключает правило и при необходимости освобождает его будущие слоты."""
        async with self._processing_lock:
            session = self.db.get_session()
            try:
                subscription = RecurringBookingRepository(session).get_by_chat_id(chat_id)
                subscription_id = subscription.id if subscription is not None else None
            finally:
                session.close()

            if subscription_id is None:
                return RecurringRuleDeletionResult(rule_deleted=False)

            event_ids: list[str] = []
            if cancel_future_appointments:
                existing_appointments = await gc_services.get_raw_user_appointments(
                    chat_id,
                    days_ahead=MAX_MANUAL_BOOKING_DAYS_AHEAD,
                )
                event_ids = [
                    event["id"]
                    for event in existing_appointments
                    if event.get("id")
                    and _event_recurring_subscription_id(event) == subscription_id
                ]

            session = self.db.get_session()
            try:
                rule_deleted = RecurringBookingRepository(session).delete_by_chat_id(chat_id)
            finally:
                session.close()

            if not (rule_deleted and event_ids):
                return RecurringRuleDeletionResult(
                    rule_deleted=rule_deleted,
                    requested=len(event_ids),
                )

            cancellation = await self.booking_service.cancel_appointments(
                event_ids,
                chat_id,
            )
            return RecurringRuleDeletionResult(
                rule_deleted=rule_deleted,
                requested=cancellation.requested,
                cancelled=cancellation.cancelled,
                already_absent=cancellation.already_absent,
                failed=cancellation.failed,
            )

    async def cancel_appointment(
            self, event_id: str, chat_id: int, *, expected_etag: str | None = None,
            cancellation_reason: str | None = None,
    ) -> bool:
        """Координирует отмену со сканированием регулярных правил."""
        async with self._processing_lock:
            result = await self.booking_service.cancel_appointment_with_details(
                event_id,
                chat_id,
                expected_etag=expected_etag,
                **({"cancellation_reason": cancellation_reason} if cancellation_reason is not None else {}),
            )
            record_recurring_skip(self.db, chat_id, result)
            return bool(result)

    async def replace_subscription_and_book(
            self,
            chat_id: int,
            day_of_week: int,
            time: str,
            user_name: str,
            telegram_contact: str | None,
            slot_info: dict,
            expected_rule: tuple | None = None,
            *,
            interval_weeks: int = 1,
            anchor_date: str | None = None,
            second_day_of_week: int | None = None,
            second_time: str | None = None,
            second_slot_info: dict | None = None,
    ) -> RecurringRuleReplacementResult:
        """Безопасно заменяет правило и его будущие автоматические записи."""
        async with self._processing_lock:
            async with self.booking_service._get_user_operation_lock(chat_id):
                try:
                    return await self.replacements.start(
                        chat_id, day_of_week, time, user_name, telegram_contact, slot_info,
                        expected_rule=expected_rule, interval_weeks=interval_weeks,
                        anchor_date=anchor_date, second_day_of_week=second_day_of_week,
                        second_time=second_time, second_slot_info=second_slot_info,
                    )
                finally:
                    self.booking_service._invalidate_appointment_batches(chat_id)

    def _load_recurring_candidates(self) -> list[RecurringBookingCandidate]:
        """Создаёт снимок данных БД, не удерживая сессию во время запросов API."""
        session = self.db.get_session()
        try:
            recurring_repository = RecurringBookingRepository(session)
            removed_orphans = recurring_repository.delete_orphans()
            if removed_orphans:
                logger.warning(
                    "Удалены осиротевшие регулярные правила без профиля клиента: %s.",
                    ", ".join(
                        f"подписка {subscription_id}, пользователь {chat_id}"
                        for subscription_id, chat_id in removed_orphans
                    ),
                )
            return recurring_repository.get_candidates()
        finally:
            session.close()

    def _subscription_is_current(self, candidate: RecurringBookingCandidate) -> bool:
        """Проверяет, что загруженное правило не удалили и не изменили."""
        session = self.db.get_session()
        try:
            # Read the rule and both pending-operation guards in one fresh
            # statement. No ORM instance or cached state crosses Calendar I/O.
            subscription = session.query(
                RecurringBooking.id, RecurringBooking.day_of_week, RecurringBooking.time,
                RecurringBooking.interval_weeks, RecurringBooking.anchor_date,
                RecurringBooking.second_day_of_week, RecurringBooking.second_time,
                or_(
                    select(PendingReschedule.chat_id).where(
                        PendingReschedule.chat_id == RecurringBooking.chat_id,
                    ).exists(),
                    select(PendingRecurringOperation.chat_id).where(
                        PendingRecurringOperation.chat_id == RecurringBooking.chat_id,
                    ).exists(),
                ).label("operation_pending"),
            ).filter(RecurringBooking.chat_id == candidate.chat_id).one_or_none()
            return bool(
                subscription
                and not subscription.operation_pending
                and rule_snapshot(subscription) == rule_snapshot(candidate)
            )
        except SQLAlchemyError as error:
            logger.error("database_operation_failed operation=RecurringBookingScheduler._subscription_is_current error_type=%s",
                         type(error).__name__)
            raise DatabaseOperationError(f"Не удалось прочитать подписку пользователя {candidate.chat_id}.") from None
        finally:
            session.close()

    def _date_is_paused(self, candidate, target_date):
        with self.db.get_session() as session:
            return pause_for_date(session, candidate, target_date)

    def _was_recurring_problem_notified(
            self,
            subscription_id: int,
            target_date: str,
    ) -> bool:
        session = self.db.get_session()
        try:
            return RecurringBookingNoticeRepository(session).was_notified(
                subscription_id,
                target_date,
            )
        finally:
            session.close()

    def _mark_recurring_problem_notified(
            self,
            subscription_id: int,
            target_date: str,
            reason: str,
    ) -> None:
        session = self.db.get_session()
        try:
            RecurringBookingNoticeRepository(session).mark_notified(
                subscription_id,
                target_date,
                reason,
            )
        finally:
            session.close()

    def _load_skipped_dates(
            self,
            subscription_id: int,
            start_date: datetime.date,
            end_date: datetime.date,
    ) -> set[str]:
        session = self.db.get_session()
        try:
            return RecurringBookingSkipRepository(session).get_dates(
                subscription_id,
                start_date.isoformat(),
                end_date.isoformat(),
            )
        finally:
            session.close()

    async def _notify_recurring_problem(
            self,
            context: ContextTypes.DEFAULT_TYPE,
            subscription: RecurringBookingCandidate,
            target_date: datetime.date,
            user_message: str,
            reason: str,
            *,
            target_time: str | None = None,
    ) -> None:
        """Отправляет уведомление о проблеме не более одного раза на целевую дату."""
        target_date_str = target_date.isoformat()
        if self._was_recurring_problem_notified(subscription.id, target_date_str):
            return

        user_message += "\n\n" + booking_timezone_label()

        admin_message = (
            f"❗️ Проблема регулярной записи для {subscription.client_name} "
            f"({subscription.chat_id}) "
            f"на {target_date.strftime('%d.%m.%Y')} в {target_time or subscription.time}: {reason}."
        )
        from .notifications import NotificationService
        notifications = getattr(self.booking_service, "notifications", None)
        if isinstance(notifications, NotificationService):
            # The date marker means both delivery intents are durable, not that
            # both Telegram sends succeeded. Each recipient retries independently
            # in the normal outbox job, outside the recurring-operation lock.
            with self.db.get_session() as session:
                with session.begin():
                    if session.get(RecurringBookingNotice, (subscription.id, target_date_str)) is not None:
                        return
                    session.add(RecurringBookingNotice(
                        subscription_id=subscription.id, target_date=target_date_str, reason=reason,
                    ))
                    # Changing a rule clears its notice markers. A new operation
                    # must not collide with a sent notice from the previous rule.
                    operation = uuid.uuid4().hex
                    notifications.enqueue(
                        f"recurring-problem:{operation}:client", subscription.chat_id, user_message,
                        subject_id=subscription.chat_id, session=session,
                    )
                    if settings.NOTIFY_USER_ID:
                        notifications.enqueue(
                            f"recurring-problem:{operation}:admin", settings.NOTIFY_USER_ID, admin_message,
                            subject_id=subscription.chat_id, session=session,
                        )
            return

        try:
            await self._send_notification(context.bot, subscription.chat_id, user_message)
        except Forbidden:
            logger.warning(f"Пользователь {subscription.chat_id} запретил отправку сообщений.")
        except TelegramError as e:
            # Временная ошибка Telegram: запись в БД не создаётся, следующая
            # ежедневная попытка сможет доставить уведомление.
            logger.error(f"Не удалось уведомить пользователя {subscription.chat_id}: {e}")
            return

        if settings.NOTIFY_USER_ID:
            try:
                await self._send_notification(
                    context.bot,
                    settings.NOTIFY_USER_ID,
                    admin_message,
                )
            except Forbidden:
                logger.warning("Администратор запретил отправку уведомления о регулярной записи.")
            except TelegramError as e:
                # Legacy callers without an outbox may repeat the client notice,
                # but must not mark a transient administrator failure delivered.
                logger.error("Recurring admin notification failed: %s.", type(e).__name__)
                return

        self._mark_recurring_problem_notified(
            subscription.id,
            target_date_str,
            reason,
        )

    async def process_recurring_bookings(self, context: ContextTypes.DEFAULT_TYPE):
        """Не допускает параллельного резервирования одних и тех же слотов."""
        if self._scan_lock.locked():
            logger.info("Обработка регулярных записей уже выполняется; запуск пропущен.")
            return
        async with self._scan_lock:
            await self._scan_recurring_bookings(context)

    async def _scan_recurring_bookings(
            self,
            context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """
        Поддерживает заполненным доступный горизонт регулярных записей.

        Бот заранее занимает опубликованные слоты выбранного расписания вплоть до
        лимита активных записей. Если слот ещё не опубликован, следующая
        периодическая проверка подхватит его позже.
        """
        logger.info("JobQueue: Запущена обработка регулярных записей...")
        subscriptions = self._load_recurring_candidates()
        if not subscriptions:
            logger.info("JobQueue: Нет активных подписок для обработки.")
            return

        today = datetime.datetime.now(DEFAULT_TIMEZONE).date()
        last_target_date = today + datetime.timedelta(
            days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1,
        )

        try:
            appointments_by_user, slots_by_date = await asyncio.gather(
                gc_services.get_user_appointments_batch(
                    (subscription.chat_id for subscription in subscriptions),
                    days_ahead=MAX_MANUAL_BOOKING_DAYS_AHEAD,
                ),
                gc_services.get_free_slots_for_date_range(
                    today,
                    last_target_date,
                ),
            )
            slots_by_date = self.absences.filter_slots(slots_by_date)
        except gc_services.CalendarServiceError as e:
            logger.error("Не удалось подготовить данные регулярных записей: %s", e)
            return

        for subscription in subscriptions:
            try:
                # Пользовательская операция ждёт только текущего клиента, не весь список.
                async with self._processing_lock:
                    await self._process_subscription(
                        context, subscription,
                        list(appointments_by_user.get(subscription.chat_id, [])),
                        slots_by_date, today, last_target_date,
                    )
            except Forbidden:
                logger.warning(
                    "Пользователь %s запретил отправку сообщений.",
                    subscription.chat_id,
                )
            except Exception as e:
                logger.error(
                    "Ошибка обработки регулярной записи %s: %s",
                    subscription.id,
                    e,
                    exc_info=True,
                )

            # Даём выполняться ожидающим операциям, не добавляя фиксированную паузу.
            await asyncio.sleep(0)

    async def _process_subscription(
            self,
            context: ContextTypes.DEFAULT_TYPE,
            subscription: RecurringBookingCandidate,
            existing_appointments: list[dict],
            slots_by_date: dict,
            today: datetime.date,
            last_target_date: datetime.date,
    ) -> None:
        """Обрабатывает одно правило под общей блокировкой изменений."""
        from .notifications import NotificationService
        durable_notifications = isinstance(getattr(self.booking_service, "notifications", None), NotificationService)
        booked_occurrences: set[tuple[datetime.date, str]] = set()
        for event in existing_appointments:
            occurrence = _event_local_occurrence(event)
            if occurrence is None:
                logger.warning(
                    "У записи пользователя %s отсутствует или некорректно "
                    "задано время начала.",
                    subscription.chat_id,
                )
                continue
            booked_occurrences.add(occurrence)

        skipped_dates = self._load_skipped_dates(
            subscription.id,
            today,
            last_target_date,
        )

        successful_bookings: list[tuple[datetime.date, dict]] = []
        problem_reported = False
        warning_horizon = today + datetime.timedelta(days=7)
        unavailable = self.absences.intervals()

        for target_date, target_time in iter_occurrences(subscription, today, last_target_date):
            target_start = DEFAULT_TIMEZONE.localize(datetime.datetime.combine(
                target_date, datetime.time.fromisoformat(target_time),
            ))
            # Calendar's future query no longer contains a finished session.
            # Its absence is not a failed booking that needs a client warning.
            if target_start <= datetime.datetime.now(DEFAULT_TIMEZONE):
                continue
            if any(first <= target_start < last for first, last in unavailable):
                # Therapist holidays are intentional, not a failed renewal.
                # Leave the rule and existing meetings unchanged.
                continue
            if not self._subscription_is_current(subscription):
                logger.info(
                    "Регулярная запись пользователя %s удалена или изменена; "
                    "обработка остановлена.",
                    subscription.chat_id,
                )
                break

            target_date_str = target_date.isoformat()
            if self._date_is_paused(subscription, target_date):
                # Pause is date-based: publish/book dates after resumption even
                # while today is inside the pause. Do not warn about empty slots.
                continue
            if target_date_str in skipped_dates:
                logger.info(
                    "Регулярная запись пользователя %s на %s намеренно "
                    "пропущена.",
                    subscription.chat_id,
                    target_date_str,
                )
                continue

            target_occurrence = (target_date, target_time)
            if target_occurrence in booked_occurrences:
                logger.info(
                    "У пользователя %s уже есть запись на %s в %s. Пропускаем.",
                    subscription.chat_id,
                    target_date_str,
                    target_time,
                )
                continue

            if await self.booking_service.check_booking_limit(
                subscription.chat_id,
                active_appointments=existing_appointments, self_service=False,
            ):
                logger.info(
                    "Горизонт регулярных записей пользователя %s заполнен до лимита.",
                    subscription.chat_id,
                )
                break

            available_slots = slots_by_date.get(target_date_str, [])
            target_slot = next(
                (
                    slot for slot in available_slots
                    if slot["time_str"] == target_time
                ),
                None,
            )

            if target_slot is None:
                if not problem_reported and target_date <= warning_horizon:
                    await self._notify_recurring_problem(
                        context,
                        subscription,
                        target_date,
                        "⚠️ Не удалось автоматически записать вас на "
                        f"{target_date.strftime('%d.%m.%Y')} в {target_time}: "
                        "свободного слота нет. Пожалуйста, выберите другое время вручную.",
                        "свободного слота нет",
                        target_time=target_time,
                    )
                    problem_reported = True
                continue

            # Изменение одного экземпляра повторяющегося события может
            # обновить ETag остальных экземпляров серии. Поэтому перед
            # каждым PATCH читаем конкретную дату заново.
            fresh_slots = self.absences.filter_day_slots(await gc_services.get_free_slots(
                target_date_str, include_recommendations=False,
            ))
            if target_start <= datetime.datetime.now(DEFAULT_TIMEZONE):
                continue
            target_slot = next(
                (
                    slot for slot in fresh_slots
                    if slot.get("event_id") == target_slot.get("event_id")
                    and slot.get("time_str") == target_time
                ),
                None,
            )
            if target_slot is None:
                if not problem_reported and target_date <= warning_horizon:
                    await self._notify_recurring_problem(
                        context,
                        subscription,
                        target_date,
                        "⚠️ Не удалось автоматически записать вас на "
                        f"{target_date.strftime('%d.%m.%Y')} в {target_time}: "
                        "слот уже изменился. Пожалуйста, выберите другое время вручную.",
                        "слот был изменён или занят",
                        target_time=target_time,
                    )
                    problem_reported = True
                continue

            if not self._subscription_is_current(subscription):
                logger.info(
                    "Регулярная запись пользователя %s удалена или изменена "
                    "перед бронированием; обработка остановлена.",
                    subscription.chat_id,
                )
                break

            try:
                if self._date_is_paused(subscription, target_date):
                    continue
                success = await self.booking_service.book_appointment(
                    chat_id=subscription.chat_id,
                    user_name=subscription.client_name,
                    telegram_contact=subscription.telegram_contact,
                    slot_info=target_slot,
                    recurring_subscription_id=subscription.id,
                )
            except BookingLimitReachedError:
                logger.info(
                    "Пользователь %s достиг лимита непосредственно перед "
                    "регулярным бронированием.",
                    subscription.chat_id,
                )
                break
            except gc_services.CalendarWriteUncertainError:
                await self._notify_recurring_problem(
                    context,
                    subscription,
                    target_date,
                    "⚠️ Не удалось подтвердить результат автоматической записи. "
                    "Проверьте раздел «Мои записи» перед ручной попыткой.",
                    "результат изменения календаря не подтверждён",
                    target_time=target_time,
                )
                problem_reported = True
                continue
            except gc_services.CalendarConflictError:
                success = False

            if success:
                booked_occurrences.add(target_occurrence)
                existing_appointments.append({
                    "start": target_slot["start_obj"],
                })
                successful_bookings.append((target_date, target_slot))
                if not durable_notifications:
                    await self.booking_service.notify_admin_of_new_booking(
                        context.bot,
                        subscription.chat_id,
                        subscription.client_name,
                        subscription.telegram_contact,
                        target_slot,
                        send_message=partial(self._send_notification, context.bot),
                    )
                logger.info(
                    "Пользователь %s автоматически записан по подписке на %s.",
                    subscription.chat_id,
                    target_date_str,
                )
            elif not problem_reported and target_date <= warning_horizon:
                await self._notify_recurring_problem(
                    context,
                    subscription,
                    target_date,
                    "⚠️ Не удалось автоматически записать вас на "
                    f"{target_date.strftime('%d.%m.%Y')} в {target_time}: "
                    "слот уже изменился. Пожалуйста, выберите другое время вручную.",
                    "слот был изменён или занят",
                    target_time=target_time,
                )
                problem_reported = True

        # Production persists each client/admin intent in BookingService before
        # returning. The normal outbox job delivers outside _processing_lock,
        # including successes before a later date fails or this process restarts.
        if successful_bookings and not durable_notifications:
            booked_lines = "\n".join(
                f"• {target_date.strftime('%d.%m.%Y')} в {slot['time_str']}"
                for target_date, slot in successful_bookings
            )
            await self._send_notification(
                context.bot,
                subscription.chat_id,
                "✅ Созданы регулярные записи:\n" + booked_lines + "\n\n" + booking_timezone_label(),
            )
