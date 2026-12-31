"""Facade used to register all background jobs in Telegram JobQueue."""

import logging
import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path

from telegram.ext import ContextTypes

from .backup_remote import RcloneBackupStorage
from .backup_status import RemoteBackupStatus
from .backups import BackupError, DatabaseBackupService
from .database import Database
from .health import HealthMonitor
from .scheduler_maintenance import MaintenanceScheduler
from .scheduler_recurring import (
    RecurringBookingCandidate,
    RecurringBookingScheduler,
)
from .scheduler_reminders import ReminderScheduler
from .services import BookingService
from .rescheduling import RescheduleService
from .recurring_pauses import RecurringPauseService, PauseRejected
from .client_admin import ClientAdminRepository, ClientDeletionBusyError, delete_client_profiles
from .repositories import ClientRepository


__all__ = ["RecurringBookingCandidate", "SchedulerService"]

logger = logging.getLogger(__name__)


class SchedulerService:
    """Совместимый фасад для фоновых задач приложения."""

    def __init__(
        self,
        db: Database,
        booking_service: BookingService,
        backup_service: DatabaseBackupService | None = None,
        health_monitor: HealthMonitor | None = None,
        remote_backup_storage: RcloneBackupStorage | None = None,
        notifications=None,
        waitlist=None,
        therapist_digests=None,
        remote_backup_status: RemoteBackupStatus | None = None,
        next_booking_reminders=None,
        goal_reminders=None,
        practice_reminders=None,
    ):
        self.db = db
        self.booking_service = booking_service
        self.backup_service = backup_service
        self.remote_backup_storage = remote_backup_storage
        self.health_monitor = health_monitor
        self.notifications = notifications
        self.waitlist = waitlist
        self.therapist_digests = therapist_digests
        self.next_booking_reminders = next_booking_reminders
        self.goal_reminders = goal_reminders
        self.practice_reminders = practice_reminders
        from .client_archive_automation import ClientArchiveAutomation
        self.client_archive_automation = ClientArchiveAutomation(db)
        self._last_next_booking_scan = None
        self._maintenance = MaintenanceScheduler(
            backup_service=backup_service,
            health_monitor=health_monitor,
            remote_backup_storage=remote_backup_storage,
            remote_backup_status=remote_backup_status,
        )
        self._reminders = ReminderScheduler(
            db, booking_service=booking_service if isinstance(booking_service, BookingService) else None,
        )
        self._recurring = RecurringBookingScheduler(db, booking_service)
        self.rescheduling = RescheduleService(db, notifications=notifications)
        from .recurring_cancellation import RecurringCancellationService
        self.recurring_cancellations = RecurringCancellationService(db, booking_service)
        self._recurring_recovery_offset = 0
        self._reschedule_recovery_cursor = None
        self._pause_recovery_cursor = None
        self.pauses = RecurringPauseService(db, booking_service)
        from .admin_booking import AdminBookingService
        self.admin_bookings = AdminBookingService(db, booking_service)
        self._client_data_lock = asyncio.Lock()
        self._active_client_operations = 0
        self._last_housekeeping = None
        self._housekeeping_lock = asyncio.Lock()
        self._history_recovery_lock = asyncio.Lock()
        self._history_recovery_cursor = None
        self._last_history_recovery = None
        logger.info("SchedulerService инициализирован с зависимостями.")

    async def check_system_health(self, context: ContextTypes.DEFAULT_TYPE):
        return await self._maintenance.check_system_health(context)

    async def archive_inactive_clients(self, context):
        async with self._client_operation():
            try:
                count = await self.client_archive_automation.scan()
                logger.info("client_archive_scan_complete archived=%s", count)
                return count
            except Exception as error:
                # Calendar/DB outages cannot become an empty activity result.
                logger.warning("client_archive_scan_deferred error_type=%s", type(error).__name__)
                return None

    @asynccontextmanager
    async def _client_operation(self):
        # Обычные фоновые задачи могут идти параллельно. Удаление профилей
        # требует их отсутствия и удерживает блокировку до завершения.
        async with self._client_data_lock:
            self._active_client_operations += 1
        try:
            yield
        finally:
            self._active_client_operations -= 1

    async def backup_database(self, context: ContextTypes.DEFAULT_TYPE):
        async with self._client_operation():
            return await self._maintenance.backup_database(context)

    async def check_and_send_reminders(self, context: ContextTypes.DEFAULT_TYPE):
        async with self._client_operation():
            return await self._reminders.check_and_send_reminders(context)

    async def scan_next_booking_reminders(self, context):
        if (self.next_booking_reminders is not None and
                (self._last_next_booking_scan is None or time.monotonic() - self._last_next_booking_scan >= 300)):
            async with self._client_operation():
                count = await self.next_booking_reminders.scan()
                self._last_next_booking_scan = time.monotonic()
                return count

    async def process_recurring_bookings(self, context: ContextTypes.DEFAULT_TYPE):
        async with self._client_operation():
            return await self._recurring.process_recurring_bookings(context)

    async def _run_notification_job(self, name, action, *args):
        # Each job retains the lifecycle guard; deletion cannot race a send.
        async with self._client_operation():
            return await self._notification_stage(name, action, *args)

    async def deliver_notifications(self, context):
        if self.notifications is not None:
            return await self._run_notification_job('delivery', self.notifications.deliver, context.bot)

    async def scan_goal_reminders(self, context):
        if self.goal_reminders is not None:
            return await self._run_notification_job('goals', self.goal_reminders.scan)

    async def scan_practice_reminders(self, context):
        if self.practice_reminders is not None:
            return await self._run_notification_job('practices', self.practice_reminders.scan)

    async def recover_meeting_history(self, context):
        return await self._run_notification_job('history', self._recover_meeting_history)

    async def notification_housekeeping(self, context):
        if self.notifications is not None:
            return await self._run_notification_job('housekeeping', self._run_housekeeping)

    async def _notification_stage(self, name, action, *args):
        """Independent stages may fail, but never retry a write in this tick.

        CancelledError deliberately propagates. Each stage owns its guard.
        """
        started = time.monotonic()
        try:
            return await action(*args)
        except Exception as error:
            logger.warning("notification_stage_failed stage=%s error_type=%s", name, type(error).__name__)
        finally:
            logger.info("notification_stage_finished stage=%s duration_ms=%d", name,
                        max(0, int((time.monotonic() - started) * 1000)))

    async def _recover_meeting_history(self):
        """Read-only repair, at most ten intents / fifteen seconds per minute.

        The ordinary client lock prevents mistaking an in-flight Calendar write
        for an abandoned one. Failures advance the cursor, not the Calendar.
        """
        if (self._history_recovery_lock.locked() or
                self._last_history_recovery is not None and
                time.monotonic() - self._last_history_recovery < 60):
            return
        from . import meeting_history
        async with self._history_recovery_lock:
            deadline = time.monotonic() + 15
            try:
                batch = meeting_history.pending_event_batch(
                    self.db, after=self._history_recovery_cursor, limit=10,
                )
                if not batch and self._history_recovery_cursor is not None:
                    self._history_recovery_cursor = None
                    batch = meeting_history.pending_event_batch(self.db, limit=10)
                for operation, event_id, chat_id in batch:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if event_id is None:
                        self._history_recovery_cursor = operation
                        continue
                    lock = self.booking_service._get_user_operation_lock(chat_id)
                    if lock.locked():
                        self._history_recovery_cursor = operation
                        continue
                    try:
                        async with lock:
                            # These journals own their own recovery protocol;
                            # a history worker must not prematurely finalize it.
                            from .database_models import RecurringPause
                            from .repositories import has_pending_booking_operation
                            with self.db.get_session() as session:
                                busy = has_pending_booking_operation(session, chat_id) or bool(
                                    session.query(RecurringPause.chat_id).filter_by(
                                        chat_id=chat_id, phase="releasing").first()
                                )
                            if busy:
                                self._history_recovery_cursor = operation
                                continue
                            await asyncio.wait_for(
                                meeting_history.reconcile_pending_event(self.db, event_id),
                                timeout=min(5, remaining),
                            )
                            # The event may now carry a different client's
                            # already-applied marker. Settle this exact intent;
                            # confirmed intents are an idempotent no-op here.
                            meeting_history.settle_uncertain(self.db, operation)
                    except Exception as error:
                        logger.warning("meeting_history_recovery_deferred error_type=%s", type(error).__name__)
                    self._history_recovery_cursor = operation
            except Exception as error:
                logger.warning("meeting_history_recovery_unavailable error_type=%s", type(error).__name__)
            # Cancellation intentionally propagates and doesn't move this clock.
            self._last_history_recovery = time.monotonic()

    async def recover_broadcasts(self, context):
        """Dispatch a tracked worker without tying job freshness to audience size."""
        service = context.application.bot_data.get("broadcast_service")
        if service is not None:
            return service.start_recovery(context.application,
                worker=lambda: self._recover_broadcast_worker(context, service))

    async def _recover_broadcast_worker(self, context, service):
        async with self._client_operation():
            return await service.recover_pending(context.bot)

    async def _run_housekeeping(self):
        """Deliver every 30 seconds; scrub old history at most hourly on success."""
        if (self._housekeeping_lock.locked() or
                (self._last_housekeeping is not None and time.monotonic() - self._last_housekeeping < 3600)):
            return
        async with self._housekeeping_lock:
            try:
                self.notifications.cleanup()
                from .appointment_history import cleanup
                cleanup(self.db)
            except Exception as error:
                # Do not hide successful delivery or expose database contents.
                # Keep the previous clock so the next delivery tick can retry.
                logger.warning("notification_housekeeping_failed error_type=%s", type(error).__name__)
            else:
                self._last_housekeeping = time.monotonic()

    async def scan_waitlist(self, context):
        if self.waitlist is not None:
            async with self._client_operation():
                return await self.waitlist.scan()

    async def send_therapist_digests(self, context):
        if self.therapist_digests is not None:
            async with self._client_operation():
                return await self.therapist_digests.run_due()

    async def admin_booking_options(self, admin_id, client_id, *, expected_client=None, selected_date=None,
                                    recurring=None, second_after=None):
        self.admin_bookings.authorize(admin_id, client_id)
        async with self._client_operation():
            async with self._recurring._processing_lock:
                async with self.booking_service._get_user_operation_lock(client_id):
                    options = {"selected_date": selected_date} if selected_date is not None else {}
                    if recurring is not None:
                        options.update(recurring=recurring, second_after=second_after)
                    return await self.admin_bookings.options(admin_id, client_id, expected_client=expected_client, **options)

    async def admin_book_recurring(self, admin_id, client_id, expected_client, recurring, first, second=None):
        self.admin_bookings.authorize(admin_id, client_id)
        async with self._client_operation(), self._recurring._processing_lock, self.booking_service._get_user_operation_lock(client_id):
            return await self.admin_bookings.book_recurring(self._recurring.replacements, admin_id, client_id,
                                                            expected_client, recurring, first, second)

    async def admin_book_appointment(self, admin_id, client_id, expected_client, slot):
        self.admin_bookings.authorize(admin_id, client_id)
        async with self._client_operation():
            async with self._recurring._processing_lock:
                async with self.booking_service._get_user_operation_lock(client_id):
                    return await self.admin_bookings.book(admin_id, client_id, expected_client, slot)

    async def admin_cancel_appointment(self, admin_id, client_id, expected_client, source):
        from .admin_client_actions import cancel
        self.admin_bookings.authorize(admin_id, client_id)
        async with self._client_operation():
            async with self._recurring._processing_lock:
                async with self.booking_service._get_user_operation_lock(client_id):
                    return await cancel(self, admin_id, client_id, expected_client, source)

    async def admin_reschedule_appointment(self, admin_id, client_id, expected_client, source, slot):
        from .admin_client_actions import reschedule
        self.admin_bookings.authorize(admin_id, client_id)
        if self._client_data_lock.locked() or self._active_client_operations:
            raise ClientDeletionBusyError("Сейчас идёт фоновая проверка. Попробуйте перенос через минуту.")
        async with self._client_data_lock:
            async with self.booking_service._get_user_operation_lock(client_id):
                return await reschedule(self, admin_id, client_id, expected_client, source, slot)

    async def review_client_operation(self, admin_id, client_id, expected_client, *, confirmation=None):
        """Admin accepts observed Calendar state; never replays Calendar writes."""
        from .operation_review import OperationReviewService
        self.admin_bookings.authorize(admin_id, client_id)
        async with self._client_operation():
            async with self._recurring._processing_lock:
                async with self.booking_service._get_user_operation_lock(client_id):
                    service = OperationReviewService(self)
                    if confirmation is None:
                        return await service.preview(admin_id, client_id, expected_client)
                    return await service.accept(admin_id, client_id, expected_client, confirmation)

    async def preview_recurring_pause(self, chat_id, resume_on):
        async with self._client_operation():
            async with self._recurring._processing_lock:
                async with self.booking_service._get_user_operation_lock(chat_id):
                    return await self.pauses.preview(chat_id, resume_on)

    async def apply_recurring_pause(self, chat_id, preview):
        async with self._client_operation():
            async with self._recurring._processing_lock:
                async with self.booking_service._get_user_operation_lock(chat_id):
                    try:
                        return await self.pauses.apply(chat_id, preview)
                    finally:
                        # Pauses release Calendar events directly and may finish
                        # only part of their batch before raising an error.
                        if self._reminders.booking_service is not None:
                            self.booking_service._invalidate_appointment_batches(chat_id)

    async def retry_recurring_pause(self, chat_id, operation):
        async with self._client_operation():
            async with self._recurring._processing_lock:
                async with self.booking_service._get_user_operation_lock(chat_id):
                    try:
                        return await self.pauses.retry(chat_id, operation)
                    finally:
                        if self._reminders.booking_service is not None:
                            self.booking_service._invalidate_appointment_batches(chat_id)

    async def recover_recurring_pauses(self, context):
        from sqlalchemy.exc import SQLAlchemyError
        from .google_calendar_services import CalendarServiceError

        if self._client_data_lock.locked() or self._active_client_operations:
            return
        async with self._client_data_lock:
            pending = self.pauses.pending_ids(after_id=self._pause_recovery_cursor, limit=10)
            if not pending and self._pause_recovery_cursor is not None:
                pending = self.pauses.pending_ids(limit=10)
            if not pending:
                self._pause_recovery_cursor = None
                return
            for chat_id in pending:
                try:
                    async with self._recurring._processing_lock:
                        async with self.booking_service._get_user_operation_lock(chat_id):
                            current = self.pauses.status(chat_id)
                            if current:
                                await self.pauses.retry(chat_id, current["operation"])
                except (PauseRejected, SQLAlchemyError, CalendarServiceError) as error:
                    logger.warning("Recurring pause recovery deferred: %s.", type(error).__name__)
                except Exception as error:
                    # A malformed journal must not starve unrelated clients.
                    # Cancellation still propagates, preserving the current item.
                    logger.error("Recurring pause recovery failed: error_type=%s", type(error).__name__)
                # Advance only after this item was attempted. An interrupted
                # page never skips its current or remaining journals.
                self._pause_recovery_cursor = chat_id

    async def delete_client_profiles(self, expected, broadcast_service):
        if (self._client_data_lock.locked() or self._active_client_operations
                or (self.notifications is not None and self.notifications.is_running)):
            raise ClientDeletionBusyError("Дождитесь окончания текущей фоновой операции.")
        async with self._client_data_lock:
            return await delete_client_profiles(self.db, self.backup_service, expected, broadcast_service)

    def _check_self_deletion_delivery(self, broadcast_service):
        if ((self.notifications is not None and self.notifications.is_running)
                or broadcast_service is None or broadcast_service.is_running):
            raise ClientDeletionBusyError("Сейчас отправляются сообщения. Дождитесь завершения и повторите удаление профиля.")
        # No pending broadcast may start while the backup/Calendar call yields.
        with self.db.get_session() as session:
            ClientAdminRepository(session).ensure_idle_broadcasts()

    async def apply_client_data_action(self, chat_id, expected, *, therapist_id=None):
        """Do not race in-flight session or optional reminders with a bulk action."""
        from .client_data import DataPreview, apply_confirmed
        from .therapy_goals import GoalRejected
        if (not isinstance(expected, DataPreview) or expected.chat_id != chat_id
                or (therapist_id is not None and expected.kind != "reminders")):
            raise GoalRejected("Откройте действие заново.")
        if (self._client_data_lock.locked() or self._active_client_operations
                or (self.notifications is not None and self.notifications.is_running)):
            raise ClientDeletionBusyError("Сейчас выполняется фоновая операция. Повторите действие через несколько секунд.")
        async with self._client_data_lock:
            if expected.kind == "therapy":
                backup_service = self.backup_service
                if (backup_service is None or Path(self.db.engine.url.database).resolve()
                        != backup_service.source_path.resolve()):
                    raise BackupError("Нет проверенного резервного копирования рабочей базы.")
                try:
                    backup = await asyncio.to_thread(backup_service.create_backup)
                except OSError:
                    raise BackupError("Не удалось создать резервную копию.") from None
                if not backup.created:
                    raise BackupError("Не создана свежая проверенная резервная копия.")
            # No await between the final delivery guard, snapshot check and commit.
            if self.notifications is not None and self.notifications.is_running:
                raise ClientDeletionBusyError("Дождитесь окончания отправки напоминаний и повторите действие.")
            apply_confirmed(self.db, chat_id, expected, therapist_id=therapist_id)

    async def delete_user_profile(self, chat_id, *, delete_calendar_appointments=False, broadcast_service):
        """Serialize explicit self-deletion with every scheduled client operation."""
        if self._client_data_lock.locked() or self._active_client_operations:
            raise ClientDeletionBusyError("Сейчас идёт фоновая проверка. Дождитесь её завершения и повторите удаление профиля.")
        async with self._client_data_lock:
            self._check_self_deletion_delivery(broadcast_service)
            with self.db.get_session() as session:
                if ClientRepository(session).get_by_id(chat_id) is None:
                    return False, 0
            backup_service = self.backup_service
            if (backup_service is None or Path(self.db.engine.url.database).resolve()
                    != backup_service.source_path.resolve()):
                raise BackupError("Нет настроенного резервного копирования рабочей базы.")
            try:
                backup = await asyncio.to_thread(backup_service.create_backup)
            except OSError as error:
                raise BackupError("Не удалось создать резервную копию.") from error
            if not backup.created:
                raise BackupError("Не создана свежая проверенная резервная копия.")
            self._check_self_deletion_delivery(broadcast_service)
            cancelled = 0
            if delete_calendar_appointments:
                cancelled = await self.booking_service.cancel_all_user_appointments(chat_id)
            # No await from this final check through commit. Scheduled operations
            # stay behind the same lock; UI clears its cache before its next await.
            self._check_self_deletion_delivery(broadcast_service)
            with self.db.get_session() as session:
                deleted = ClientRepository(session).delete_all_user_data(chat_id)
            return deleted, cancelled

    async def reschedule_appointment(self, chat_id, source, slot):
        if self._client_data_lock.locked() or self._active_client_operations:
            raise ClientDeletionBusyError("Сейчас идёт фоновая проверка. Попробуйте перенос через минуту.")
        async with self._client_data_lock:
            async with self.booking_service._get_user_operation_lock(chat_id):
                return await self.rescheduling.start(chat_id, source, slot)

    async def recover_recurring_operations(self, context):
        """Bounded replay; final outcomes are delivered by the durable outbox."""
        if self._client_data_lock.locked() or self._active_client_operations:
            return
        from sqlalchemy.exc import SQLAlchemyError
        from .database_models import PendingRecurringOperation
        from .repositories import DatabaseOperationError
        from . import google_calendar_services as calendar
        async with self._client_data_lock:
            with self.db.get_session() as session:
                rows = session.query(PendingRecurringOperation.chat_id, PendingRecurringOperation.kind).order_by(
                    PendingRecurringOperation.chat_id,
                ).all()
            if not rows:
                self._recurring_recovery_offset = 0
                return
            offset = self._recurring_recovery_offset % len(rows)
            batch = (rows[offset:] + rows[:offset])[:10]
            self._recurring_recovery_offset = (offset + len(batch)) % len(rows)
            for chat_id, kind in batch:
                async with self._recurring._processing_lock:
                    async with self.booking_service._get_user_operation_lock(chat_id):
                        try:
                            service = (self.recurring_cancellations if kind == "cancellation"
                                       else self._recurring.replacements if kind == "replacement" else None)
                            if service is None:
                                raise DatabaseOperationError("Unknown recurring operation kind")
                            await service.resume(chat_id)
                        except (SQLAlchemyError, DatabaseOperationError, calendar.CalendarServiceError) as error:
                            logger.warning("Recurring operation recovery deferred: error_type=%s", type(error).__name__)
                        except Exception as error:
                            # A damaged journal must not starve other clients in
                            # this batch. Cancellation/process shutdown still propagates.
                            logger.error("Recurring operation recovery failed: error_type=%s", type(error).__name__)
                        finally:
                            self.booking_service._invalidate_appointment_batches(chat_id)

    async def recover_reschedules(self, context):
        from .reschedule_notifications import notify_reschedule
        if self._client_data_lock.locked() or self._active_client_operations:
            return
        started = time.monotonic()
        attempted, deferred = 0, 0
        async with self._client_data_lock:
            batch = self.rescheduling.pending_ids(after_id=self._reschedule_recovery_cursor, limit=10)
            if not batch and self._reschedule_recovery_cursor is not None:
                self._reschedule_recovery_cursor = None
                batch = self.rescheduling.pending_ids(limit=10)
            for chat_id in batch:
                # Check between complete attempts only: never cancel a Calendar
                # write on a scheduler timeout or assume it did not happen.
                if time.monotonic() - started >= 15:
                    deferred += len(batch) - attempted
                    break
                attempted += 1
                try:
                    async with self.booking_service._get_user_operation_lock(chat_id):
                        result = await self.rescheduling.resume(chat_id)
                    if result and result.status in ('success', 'unchanged'):
                        await notify_reschedule(context.bot, chat_id, result, include_client=True,
                                                notifications=self.notifications)
                    elif result and result.status == 'review':
                        data = self.rescheduling.pending(chat_id)
                        if not data.get('review_notified'):
                            if await notify_reschedule(context.bot, chat_id, result, include_client=True,
                                                       notifications=self.notifications):
                                data['review_notified'] = True
                                self.rescheduling._save(chat_id, data)
                except Exception as error:
                    deferred += 1
                    logger.warning('reschedule_recovery_deferred error_type=%s', type(error).__name__)
                finally:
                    self._reschedule_recovery_cursor = chat_id
        logger.info('reschedule_recovery_finished attempted=%d deferred=%d duration_ms=%d',
                    attempted, deferred, max(0, int((time.monotonic() - started) * 1000)))

    async def set_user_blocked(self, chat_id, blocked, *, expected, actor, broadcast_service):
        from .access_control import UserAccessRepository
        from .client_admin import ClientAdminRepository

        if (self._client_data_lock.locked() or self._active_client_operations
                or broadcast_service is None or broadcast_service.is_running):
            raise ClientDeletionBusyError("Дождитесь завершения фоновой задачи или рассылки.")
        async with self._client_data_lock:
            # No await between the checks and commit: jobs cannot start in between.
            with self.db.get_session() as session:
                ClientAdminRepository(session).ensure_idle_broadcasts()
            with self.db.get_session() as session:
                UserAccessRepository(session).set_blocked(
                    chat_id, blocked, expected=expected, actor=actor,
                )

    async def delete_recurring_booking(
            self,
            chat_id: int,
            cancel_future_appointments: bool = False,
    ):
        async with self._client_operation():
            return await self._recurring.delete_subscription(
                chat_id,
                cancel_future_appointments=cancel_future_appointments,
            )

    async def cancel_appointment(
            self, event_id: str, chat_id: int, *, expected_etag: str | None = None,
            cancellation_reason: str | None = None,
    ) -> bool:
        async with self._client_operation():
            return await self._recurring.cancel_appointment(
                event_id, chat_id, expected_etag=expected_etag,
                **({"cancellation_reason": cancellation_reason} if cancellation_reason is not None else {}),
            )

    async def replace_recurring_booking(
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
    ):
        async with self._client_operation():
            return await self._recurring.replace_subscription_and_book(
                chat_id=chat_id,
                day_of_week=day_of_week,
                time=time,
                user_name=user_name,
                telegram_contact=telegram_contact,
                slot_info=slot_info,
                expected_rule=expected_rule,
                interval_weeks=interval_weeks,
                anchor_date=anchor_date,
                second_day_of_week=second_day_of_week,
                second_time=second_time,
                second_slot_info=second_slot_info,
            )
