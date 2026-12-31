"""Scheduled health checks and database backups."""

import asyncio
import datetime
import logging
import time

from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .admin_alerts import ALERT_AFTER_SECONDS
from .backup_remote import RcloneBackupStorage, RemoteBackupError
from .backup_status import BackupStatusError, RemoteBackupStatus
from .backups import BackupError, DatabaseBackupService
from .config import DEFAULT_TIMEZONE, settings
from .health import HealthMonitor


logger = logging.getLogger(__name__)
BACKUP_RECHECK_JOB = "database_backup_recheck"


class MaintenanceScheduler:
    def __init__(
        self,
        backup_service: DatabaseBackupService | None = None,
        health_monitor: HealthMonitor | None = None,
        remote_backup_storage: RcloneBackupStorage | None = None,
        remote_backup_status: RemoteBackupStatus | None = None,
    ):
        self.backup_service = backup_service
        self.remote_backup_storage = remote_backup_storage
        self.health_monitor = health_monitor
        self.remote_backup_status = remote_backup_status
        self._backup_lock = asyncio.Lock()
        self._backup_failed_at = None
        self._backup_reported = False
        self._backup_recheck = None
        self._pending_backup_notice = None

    async def _notify_admin(self, bot, message: str) -> bool:
        try:
            await bot.send_message(settings.NOTIFY_USER_ID, message)
        except TelegramError as notification_error:
            logger.error(
                "Не удалось уведомить администратора об ошибке бэкапа: %s",
                type(notification_error).__name__,
            )
            return False
        return True

    async def _send_pending_backup_notice(self, bot):
        if self._pending_backup_notice and settings.MONITORING_NOTIFY_ADMIN and settings.NOTIFY_USER_ID:
            if await self._notify_admin(bot, self._pending_backup_notice):
                self._backup_reported = True
                self._pending_backup_notice = None

    async def check_system_health(self, context: ContextTypes.DEFAULT_TYPE):
        """Запускает проверку состояния БД, календаря, Telegram и heartbeat."""
        if not self.health_monitor:
            logger.warning("Мониторинг состояния не настроен.")
            return
        await self.health_monitor.run_check(context.bot)
        if self._pending_backup_notice:
            async with self._backup_lock:
                await self._send_pending_backup_notice(context.bot)

    async def backup_database(self, context: ContextTypes.DEFAULT_TYPE):
        """Создаёт ежедневную копию БД и сообщает администратору только об ошибке."""
        # Startup and daily jobs must not overwrite each other's latest attempt.
        async with self._backup_lock:
            job = getattr(context, "job", None)
            if getattr(job, "name", None) == BACKUP_RECHECK_JOB:
                if job is not self._backup_recheck:
                    return  # A newer scheduled backup has already cleared this incident.
                self._backup_recheck = None
            problem = await self._backup_database()
            if not problem:
                self._backup_failed_at = None
                self._backup_recheck = None
                self._pending_backup_notice = None
                self._backup_reported = False
                return
            now = time.monotonic()
            if self._backup_failed_at is None:
                self._backup_failed_at = now
            remaining = ALERT_AFTER_SECONDS - (now - self._backup_failed_at)
            if remaining > 0:
                queue = getattr(context, "job_queue", None)
                if queue is not None and self._backup_recheck is None:
                    # The normal scheduler callback also holds the client-operation guard.
                    callback = getattr(job, "callback", None) or self.backup_database
                    self._backup_recheck = queue.run_once(callback, when=remaining, name=BACKUP_RECHECK_JOB)
            elif not self._backup_reported:
                self._pending_backup_notice = problem
                await self._send_pending_backup_notice(context.bot)

    async def _record_failure(self, attempt, kind):
        if attempt is not None:
            try:
                await asyncio.to_thread(self.remote_backup_status.fail, attempt, kind)
            except (BackupStatusError, OSError):
                logger.error("Не удалось сохранить состояние ошибки резервирования.")

    async def _backup_database(self) -> str | None:
        if not self.backup_service:
            logger.warning("Сервис резервного копирования не настроен.")
            return

        attempt = None
        status_unavailable = False
        if self.remote_backup_storage and self.remote_backup_status:
            try:
                attempt = await asyncio.to_thread(self.remote_backup_status.begin)
            except (BackupStatusError, OSError):
                status_unavailable = True
                logger.error("Не удалось начать учёт состояния резервирования.")

        try:
            result = await asyncio.to_thread(
                self.backup_service.create_daily_backup,
                datetime.datetime.now(DEFAULT_TIMEZONE),
            )
        except (BackupError, OSError) as e:
            await self._record_failure(attempt, "local_backup")
            logger.error("Резервное копирование базы не выполнено: %s", e, exc_info=True)
            return "❗️ Повторная попытка резервирования тоже не удалась. Не удалось создать или проверить копию базы."

        if result.created:
            logger.info(
                "Ежедневный бэкап готов: %s; удалено устаревших: %s.",
                result.path,
                result.removed_count,
            )
        else:
            logger.info("Проверенный бэкап за сегодня уже существует: %s.", result.path)

        if not self.remote_backup_storage:
            return
        try:
            evidence = None
            if attempt is not None:
                evidence = await asyncio.to_thread(
                    self.remote_backup_status.fingerprint, result.path,
                )
            remote_result = await asyncio.to_thread(
                self.remote_backup_storage.upload,
                result.path,
            )
            if attempt is not None:
                await asyncio.to_thread(self.remote_backup_status.succeed, attempt, evidence)
        except (RemoteBackupError, BackupStatusError, OSError) as e:
            await self._record_failure(attempt, "remote_upload")
            logger.error(
                "Локальный бэкап готов, но внешняя копия не подтверждена: %s",
                e,
                exc_info=True,
            )
            return "❗️ Локальная копия готова. Повторная загрузка во внешнее хранилище не подтверждена."

        if status_unavailable:
            # The ledger is diagnostic evidence, not a prerequisite for copying
            # the verified backup. Never label an unrecorded attempt confirmed.
            logger.warning("Внешняя копия загружена, но состояние резервирования не сохранено.")
            return "❗️ После повторной попытки бот по-прежнему не может сохранить состояние резервирования."
        else:
            logger.info("Внешний бэкап подтверждён: %s.", remote_result.remote_path)
