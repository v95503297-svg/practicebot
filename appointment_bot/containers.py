# Файл: appointment_bot/containers.py

from dependency_injector import containers, providers

from .backup_remote import RcloneBackupStorage
from .backup_status import RemoteBackupStatus
from .backups import DatabaseBackupService
from .broadcast_service import BroadcastService
from .config import (
    BACKUP_DIRECTORY_PATH,
    DATABASE_FILE_PATH,
    HEALTH_STATUS_FILE_PATH,
    RCLONE_CONFIG_FILE_PATH,
    settings,
    setup_logging,
)
from .database import Database
from .services import BookingService
from .scheduler import SchedulerService
from .health import HealthMonitor
from .notifications import NotificationService
from .waitlist import WaitlistService
from .therapist_digests import TherapistDigestService
from .next_booking_reminders import NextBookingReminderService
from .goal_reminders import GoalReminderService


class Container(containers.DeclarativeContainer):
    """
    Главный контейнер зависимостей для приложения.
    """
    config = providers.Object(settings)

    logging_setup = providers.Resource(setup_logging)

    # Провайдер для БД теперь просто ждет готовый объект,
    # который мы создадим и "внедрём" в main.py.
    db = providers.Singleton(Database)
    notifications = providers.Singleton(NotificationService, db=db)
    goal_reminders = providers.Singleton(GoalReminderService, db=db, notifications=notifications)
    practice_reminders = providers.Singleton(GoalReminderService, db=db, notifications=notifications, kind="practices")
    therapist_digests = providers.Singleton(TherapistDigestService, db=db, notifications=notifications)

    # BookingService должен быть определен раньше, т.к. он нужен для SchedulerService
    # Один экземпляр нужен всем обработчикам и планировщику: внутри сервиса
    # находятся общие блокировки операций каждого пользователя.
    booking_service = providers.Singleton(
        BookingService, notifications=notifications, db=db,
    )
    waitlist = providers.Singleton(
        WaitlistService, db=db, booking_service=booking_service, notifications=notifications,
    )
    next_booking_reminders = providers.Singleton(
        NextBookingReminderService, db=db, booking_service=booking_service, notifications=notifications,
    )

    backup_service = providers.Singleton(
        DatabaseBackupService,
        source_path=DATABASE_FILE_PATH,
        backup_directory=BACKUP_DIRECTORY_PATH,
        retention_days=settings.BACKUP_RETENTION_DAYS,
    )

    remote_backup_storage = (
        providers.Singleton(
            RcloneBackupStorage,
            destination=settings.BACKUP_REMOTE_DESTINATION,
            executable=settings.RCLONE_EXECUTABLE,
            config_file=RCLONE_CONFIG_FILE_PATH,
            timeout_seconds=settings.BACKUP_REMOTE_TIMEOUT_SECONDS,
            max_attempts=settings.BACKUP_REMOTE_MAX_ATTEMPTS,
        )
        if settings.BACKUP_REMOTE_ENABLED
        else providers.Object(None)
    )

    remote_backup_status = (
        providers.Singleton(
            RemoteBackupStatus,
            backup_directory=BACKUP_DIRECTORY_PATH,
            destination=settings.BACKUP_REMOTE_DESTINATION,
        )
        if settings.BACKUP_REMOTE_ENABLED
        else providers.Object(None)
    )

    health_monitor = providers.Singleton(
        HealthMonitor,
        db=db,
        status_file=HEALTH_STATUS_FILE_PATH,
        admin_id=settings.NOTIFY_USER_ID,
        notify_admin=settings.MONITORING_NOTIFY_ADMIN,
        heartbeat_url=settings.EXTERNAL_HEARTBEAT_URL,
        failure_heartbeat_url=settings.EXTERNAL_HEARTBEAT_FAILURE_URL,
        remote_backup_status=remote_backup_status,
        backup_reports_errors=settings.BACKUP_ENABLED and settings.BACKUP_REMOTE_ENABLED,
    )

    broadcast_service = providers.Singleton(
        BroadcastService,
        db=db,
        delay_seconds=settings.BROADCAST_DELAY_SECONDS,
        max_attempts=settings.BROADCAST_MAX_ATTEMPTS,
    )

    scheduler_service = providers.Factory(
        SchedulerService,
        db=db,
        booking_service=booking_service,
        backup_service=backup_service,
        remote_backup_storage=remote_backup_storage,
        remote_backup_status=remote_backup_status,
        health_monitor=health_monitor,
        notifications=notifications,
        waitlist=waitlist,
        therapist_digests=therapist_digests,
        next_booking_reminders=next_booking_reminders,
        goal_reminders=goal_reminders,
        practice_reminders=practice_reminders,
    )
