# Файл: appointment_bot/main.py

import logging
import datetime
import sys
import warnings
from telegram.warnings import PTBUserWarning
from telegram.request import HTTPXRequest
from telegram.ext import (Application, CommandHandler, MessageHandler, filters,
                          ConversationHandler, CallbackQueryHandler, ApplicationHandlerStop)

from .config import initialize_runtime, setup_logging
from .practice import SetupError
try:
    initialize_runtime()
except (SetupError, OSError) as exc:
    raise SystemExit(str(exc)) from None
setup_logging()

from .containers import Container
from . import texts
from .handlers.states import State
from .handlers import (
    admin_booking_handlers,
    admin_client_card_handlers,
    admin_absence_handlers,
    admin_attendance_handlers,
    admin_digest_handlers,
    admin_session_link_handlers,
    admin_panel_handlers,
    admin_target_broadcast_handlers,
    admin_archive_handlers,
    appointment_card_handlers,
    appointment_handlers,
    booking_handlers,
    cancellation_handlers,
    client_statistics_handlers,
    client_data_handlers,
    meeting_history_handlers,
    next_booking_handlers,
    therapy_goal_handlers,
    common_utils,
    feedback_handlers,
    profile_deletion_handlers,
    profile_edit_handlers,
    profile_registration_handlers,
    reminder_handlers,
    reschedule_handlers,
    session_link_handlers,
    start_handlers,
    statistics_handlers,
    subscription_handlers,
    subscription_pause_handlers,
    therapist_handlers,
    timezone_handlers,
    waitlist_handlers,
)
from .database import Database
from .access_control import build_access_handler
from .interaction_limits import InteractionUpdateQueue, build_interaction_limit_handler
from .config import (
    DATABASE_FILE_PATH,
    DEFAULT_TIMEZONE,
    settings,
    validate_runtime_configuration,
)
from . import google_calendar_client as calendar_client
from .broadcast_service import BroadcastService
from .telegram_polling import PollingBot
from .admin_alerts import callback_origin, observed_job, record_success


class _MonitoredConversation(ConversationHandler):
    async def handle_update(self, update, application, check_result, context):
        # PTB's conversation check_result carries the actual selected handler.
        callback = check_result[2].callback
        try:
            result = await super().handle_update(update, application, check_result, context)
        except ApplicationHandlerStop:
            raise
        except Exception as error:
            vars(error)["_appointment_action_origin"] = callback_origin(callback)
            raise
        record_success(application, "action", callback)
        return result


def _mixed_update_conversation_handler(**kwargs) -> ConversationHandler:
    """Создаёт диалог, намеренно привязанный к пользователю и чату, а не сообщению."""
    # Сценарии начинаются текстовой кнопкой и продолжаются callback-кнопками уже
    # другого сообщения. Поэтому per_message=True здесь некорректен. PTB выдаёт
    # общее предупреждение для любого такого сочетания, даже когда оно осознанно.
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"If 'per_message=False', 'CallbackQueryHandler'.*",
            category=PTBUserWarning,
        )
        return _MonitoredConversation(**kwargs)


async def _initialize_http_client(_application: Application) -> None:
    """Подготавливает сетевой клиент и продолжает незавершённые рассылки."""
    calendar_client.initialize_http_client()
    broadcast_service = _application.bot_data.get("broadcast_service")
    if isinstance(broadcast_service, BroadcastService):
        resumed_count = broadcast_service.resume_pending(_application)
        if resumed_count:
            logging.getLogger(__name__).info(
                "Возобновлено незавершённых рассылок: %s.",
                resumed_count,
            )


async def _close_http_client(_application: Application) -> None:
    """Освобождает сетевые ресурсы при штатной остановке бота."""
    await calendar_client.close_http_client()


async def _ignore_edited_update(_update, _context) -> None:
    """Editing an earlier message is not a new answer or command to the bot."""
    raise ApplicationHandlerStop


def register_update_guards(application, db) -> None:
    """Register the same early update guards for production and offline routing."""
    if isinstance(application.update_queue, InteractionUpdateQueue) and application.concurrent_updates != 1:
        raise ValueError("InteractionUpdateQueue requires sequential update processing")
    # Stop before access checks, pending-operation recovery or conversation entry:
    # these may otherwise clear drafts or treat an edited button as a new action.
    application.add_handler(MessageHandler(filters.UpdateType.EDITED, _ignore_edited_update, block=True), group=-110)
    application.add_handler(common_utils.build_private_chat_guard(), group=-109)
    application.add_handler(build_interaction_limit_handler(), group=-105)
    application.add_handler(build_access_handler(db), group=-100)
    application.add_handler(reschedule_handlers.build_pending_reschedule_guard(db), group=-90)


def build_conversation_handler() -> ConversationHandler:
    """Единый диалог: переход в меню завершает любой незаконченный сценарий."""
    main_menu_entry_filter = filters.Text(
        texts.MAIN_MENU_OPTIONS_TEXTS + texts.LEGACY_MAIN_MENU_TEXTS
    )
    return _mixed_update_conversation_handler(
        entry_points=[
            *subscription_pause_handlers.entry_handlers(),
            *waitlist_handlers.entry_handlers(),
            *appointment_card_handlers.entry_handlers(),
            *admin_panel_handlers.entry_handlers(),
            *admin_target_broadcast_handlers.entry_handlers(),
            *admin_archive_handlers.entry_handlers(),
            *admin_booking_handlers.entry_handlers(),
            *admin_client_card_handlers.entry_handlers(),
            *admin_absence_handlers.entry_handlers(),
            *admin_attendance_handlers.entry_handlers(),
            *admin_digest_handlers.entry_handlers(),
            *admin_session_link_handlers.entry_handlers(),
            *session_link_handlers.entry_handlers(),
            *therapist_handlers.entry_handlers(),
            *feedback_handlers.entry_handlers(),
            *client_statistics_handlers.entry_handlers(),
            *meeting_history_handlers.entry_handlers(),
            *timezone_handlers.entry_handlers(),
            *next_booking_handlers.entry_handlers(),
            *therapy_goal_handlers.entry_handlers(),
            *client_data_handlers.entry_handlers(),
            CommandHandler('stats', statistics_handlers.show_client_statistics),
            MessageHandler(filters.Text([texts.STATISTICS_TEXT, texts.LEGACY_STATISTICS_TEXT]), statistics_handlers.show_client_statistics),
            MessageHandler(filters.Text([texts.PROFILE_MENU_TEXT, "Управление информацией обо мне"]),
                           profile_edit_handlers._display_user_info_menu),
            MessageHandler(filters.Text([texts.PROFILE_SETTINGS_TEXT]), profile_edit_handlers.show_settings),
            CommandHandler('start', start_handlers.start_bot),
            MessageHandler(filters.Text([texts.RESTART_BUTTON_TEXT]), start_handlers.start_bot),
            MessageHandler(main_menu_entry_filter, start_handlers.start_choice),
        ],
        states={
            **subscription_pause_handlers.state_handlers(),
            **waitlist_handlers.state_handlers(),
            **admin_panel_handlers.state_handlers(),
            **admin_target_broadcast_handlers.state_handlers(),
            **admin_archive_handlers.state_handlers(),
            **admin_booking_handlers.state_handlers(),
            **admin_client_card_handlers.state_handlers(),
            **admin_absence_handlers.state_handlers(),
            **admin_digest_handlers.state_handlers(),
            **admin_session_link_handlers.state_handlers(),
            **therapist_handlers.state_handlers(),
            **feedback_handlers.state_handlers(),
            **client_statistics_handlers.state_handlers(),
            **meeting_history_handlers.state_handlers(),
            **timezone_handlers.state_handlers(),
            **next_booking_handlers.state_handlers(),
            **therapy_goal_handlers.state_handlers(),
            **client_data_handlers.state_handlers(),
            State.PROFILE_MENU: [MessageHandler(filters.TEXT & ~filters.COMMAND,
                                               profile_edit_handlers.handle_profile_menu_choice)],
            State.CHOOSING: [MessageHandler(filters.TEXT & ~filters.COMMAND, start_handlers.start_choice)],
            State.BOOKING_MENU: [MessageHandler(filters.TEXT & ~filters.COMMAND, start_handlers.handle_booking_menu_choice)],
            State.VIEWING_APPOINTMENTS: [CallbackQueryHandler(
                appointment_handlers.handle_my_appointments_action,
                pattern=r"^my_appointments:(refresh|menu|history|cancel|cancel_all|reschedule|page_[0-9]+):[0-9a-f]{8}$",
            )],
            State.RESCHEDULING: [CallbackQueryHandler(
                reschedule_handlers.handle_reschedule, pattern=r"^move:",
            )],
            State.MANAGE_APPOINTMENTS_MENU: [MessageHandler(filters.TEXT & ~filters.COMMAND,
                                                            appointment_handlers.handle_manage_appointments_menu_choice)],
            State.NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND,
                                        profile_registration_handlers.handle_name)],
            State.TG_USERNAME_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND,
                               profile_registration_handlers.handle_tg_username_input)],
            State.DATE: [
                CallbackQueryHandler(
                    booking_handlers.handle_date_callback,
                    pattern=r"^(select_date|date_page):.*|^cancel_to_main_menu$",
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, booking_handlers.handle_manual_date_input)
            ],
            State.TIME: [CallbackQueryHandler(
                booking_handlers.handle_time_callback,
                pattern=r"^select_time:.*|^(cancel_to_main_menu|booking_back_dates)$",
            )],
            State.CONFIRMING_BOOKING: [CallbackQueryHandler(
                booking_handlers.handle_booking_confirmation,
                pattern=r"^booking_(confirm|time|date|cancel):[0-9a-f]{8}$",
            )],
            State.CANCEL_DATE: [CallbackQueryHandler(
                cancellation_handlers.handle_cancel_callback,
                pattern=r"^(cancel_page|cancel_all|select_cancel|cancel_reason):.*|^cancel_to_main_menu$",
            )],
            State.CONFIRMING_CANCELLATION: [CallbackQueryHandler(
                cancellation_handlers.handle_cancel_callback,
                pattern=r"^cancel_one:(confirm|keep|back):[0-9a-f]{8}$|^cancel_reason:",
            )],
            State.CANCELLATION_REASON: [
                CallbackQueryHandler(cancellation_handlers.handle_cancel_callback, pattern=r"^cancel_reason:"),
                MessageHandler(filters.ALL & ~filters.COMMAND, cancellation_handlers.handle_cancel_reason_text),
            ],
            State.EDIT_INFO_MENU: [
                MessageHandler(filters.TEXT & ~filters.COMMAND,
                               profile_edit_handlers.handle_edit_info_menu_choice)],
            State.DELETING_USER: [
                CallbackQueryHandler(
                    profile_deletion_handlers.handle_delete_confirmation,
                    pattern=r"^delete_confirm:(db_only|all|cancel):[0-9a-f]{8}$",
                )
            ],
            State.SETTING_REMINDER: [
                CallbackQueryHandler(
                    reminder_handlers.handle_reminder_hour_selection,
                    pattern=r"^(set_reminder|reminder):",
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, reminder_handlers.handle_reminder_hour_text_input)
            ],
            State.MANAGE_SUBSCRIPTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, subscription_handlers.handle_manage_subscription_choice)
            ],
            State.CONFIRMING_SUBSCRIPTION_DELETE: [
                CallbackQueryHandler(
                    subscription_handlers.handle_subscription_delete_confirmation,
                    pattern=r"^subscription_delete:(confirm|keep|cancel_automatic|cancel):[0-9a-f]{8}$",
                )
            ],
            State.CHOOSING_SUB_DATE: [
                CallbackQueryHandler(
                    subscription_handlers.handle_sub_date_selection,
                    pattern=r"^(sub_select_date|sub_date_page):.*|^(cancel_to_main_menu|sub_date_back)$",
                )
            ],
            State.CHOOSING_SUB_FREQUENCY: [
                CallbackQueryHandler(subscription_handlers.handle_sub_frequency_selection, pattern=r"^sub_frequency:"),
            ],
            State.CHOOSING_SUB_TIME: [
                CallbackQueryHandler(subscription_handlers.handle_sub_time_selection, pattern="^sub_time:.*")
            ],
            State.CONFIRMING_SUBSCRIPTION: [
                CallbackQueryHandler(
                    subscription_handlers.handle_sub_booking_confirmation,
                    pattern=r"^sub_booking:(confirm|time|date|restart|cancel):[0-9a-f]{8}$",
                )
            ],
        },
        fallbacks=[
            CommandHandler('start', start_handlers.start_bot),
            CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart),
        ],
        allow_reentry=True,
        per_user=True,
        per_chat=True,
    )


def main() -> int:
    """Главная функция для запуска и настройки бота."""
    container = Container()
    container.logging_setup()
    logger = logging.getLogger(__name__)

    try:
        validate_runtime_configuration()
        calendar_client.initialize_credentials()
    except (EnvironmentError, calendar_client.CalendarServiceError) as e:
        logger.critical("Рабочая конфигурация не прошла проверку: %s", e)
        return 1

    try:
        container.wire(modules=[sys.modules[__name__],
                                ".handlers.start_handlers",
                                ".handlers.profile_registration_handlers",
                                ".handlers.profile_edit_handlers",
                                ".handlers.profile_deletion_handlers",
                                ".handlers.appointment_handlers",
                                ".handlers.booking_handlers",
                                ".handlers.cancellation_handlers",
                                ".handlers.reminder_handlers",
                                ".handlers.admin_handlers",
                                ".handlers.admin_clients_handlers",
                                ".handlers.subscription_handlers",
                                ".scheduler"])
        logger.info("Контейнер зависимостей успешно настроен и связан.")
    except Exception as e:
        logger.critical(f"Критическая ошибка при настройке контейнера: {e}", exc_info=True)
        return 1

    try:
        # Создаем и внедряем объект БД вручную
        DATABASE_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        db_instance = Database(f"sqlite:///{DATABASE_FILE_PATH.as_posix()}")
        db_instance.migrate()
        # "Подменяем" провайдер в контейнере на наш готовый объект
        container.db.override(db_instance)
        logger.info("База данных успешно инициализирована и внедрена в контейнер.")
    except Exception as e:
        logger.critical(f"Критическая ошибка при инициализации БД: {e}", exc_info=True)
        return 1

    application = (
        Application.builder()
        .bot(PollingBot(
            token=container.config().TELEGRAM_TOKEN,
            # Preserve ApplicationBuilder's separate default pools.
            request=HTTPXRequest(connection_pool_size=256),
            get_updates_request=HTTPXRequest(connection_pool_size=1),
        ))
        .update_queue(InteractionUpdateQueue())
        .concurrent_updates(False)
        .post_init(_initialize_http_client)
        .post_shutdown(_close_http_client)
        .build()
    )

    application.bot_data["di_container"] = container
    application.bot_data["db"] = db_instance
    from .therapist_absences import TherapistAbsenceService
    application.bot_data["absence_service"] = TherapistAbsenceService(db_instance)
    from .session_links import ClientSessionLinkService
    application.bot_data["session_link_service"] = ClientSessionLinkService(db_instance)
    from .attendance import AttendanceService
    application.bot_data["attendance_service"] = AttendanceService(db_instance)
    register_update_guards(application, db_instance)
    logger.info("DI контейнер сохранен в bot_data.")

    scheduler_service = container.scheduler_service()
    health_monitor = container.health_monitor()
    broadcast_service = container.broadcast_service()
    application.bot_data["health_monitor"] = health_monitor
    application.bot_data["broadcast_service"] = broadcast_service
    application.bot_data["scheduler_service"] = scheduler_service
    application.bot_data["notifications"] = container.notifications()
    application.bot_data["therapist_digests"] = container.therapist_digests()
    application.bot_data["next_booking_reminders"] = container.next_booking_reminders()
    waitlist = container.waitlist()
    application.bot_data["waitlist"] = waitlist
    container.notifications().register_validator("waitlist", waitlist.validate_offer)
    job_queue = application.job_queue

    job_queue.run_daily(
        observed_job(scheduler_service.archive_inactive_clients),
        time=datetime.time(hour=6, tzinfo=DEFAULT_TIMEZONE), days=(1,),  # Monday in PTB.
        name="client_archive_scan", job_kwargs={"max_instances": 1, "coalesce": True},
    )

    job_queue.run_repeating(
        observed_job(scheduler_service.deliver_notifications), interval=30, first=5,
        name="notification_delivery", job_kwargs={"max_instances": 1, "coalesce": True},
    )
    for callback, interval, first, name in (
        (scheduler_service.scan_goal_reminders, 30, 7, 'goal_reminder_scan'),
        (scheduler_service.scan_practice_reminders, 30, 9, 'practice_reminder_scan'),
        (scheduler_service.scan_next_booking_reminders, 300, 11, 'next_booking_scan'),
        (scheduler_service.recover_meeting_history, 60, 13, 'meeting_history_recovery'),
        (scheduler_service.notification_housekeeping, 30, 17, 'notification_housekeeping'),
    ):
        job_queue.run_repeating(observed_job(callback), interval=interval, first=first, name=name,
                                job_kwargs={"max_instances": 1, "coalesce": True})

    job_queue.run_repeating(
        observed_job(scheduler_service.scan_waitlist), interval=300, first=90,
        name="waitlist_scan",
    )

    job_queue.run_repeating(
        observed_job(scheduler_service.send_therapist_digests), interval=60, first=20,
        name="therapist_digest_scan", job_kwargs={"max_instances": 1, "coalesce": True},
    )

    job_queue.run_repeating(
        observed_job(scheduler_service.recover_reschedules), interval=30, first=3,
        name="reschedule_recovery",
    )

    job_queue.run_repeating(
        observed_job(scheduler_service.recover_recurring_pauses), interval=30, first=4,
        name="recurring_pause_recovery",
    )

    job_queue.run_repeating(
        observed_job(scheduler_service.recover_recurring_operations), interval=30, first=5,
        name="recurring_operation_recovery",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )

    job_queue.run_repeating(
        observed_job(scheduler_service.recover_broadcasts), interval=30, first=15,
        name="broadcast_recovery",
        job_kwargs={"max_instances": 1, "coalesce": True},
    )

    if settings.MONITORING_ENABLED:
        job_queue.run_repeating(
            observed_job(scheduler_service.check_system_health),
            interval=settings.MONITORING_INTERVAL_SECONDS,
            first=15,
            name="system_health_check",
        )
        logger.info("Мониторинг состояния бота добавлен в очередь.")

    job_queue.run_repeating(
        observed_job(scheduler_service.check_and_send_reminders),
        interval=datetime.timedelta(minutes=1),
        first=10,
        name="reminder_check", job_kwargs={"max_instances": 1, "coalesce": True},
    )
    logger.info("Задача для проверки напоминаний добавлена в очередь.")

    job_queue.run_repeating(
        observed_job(scheduler_service.process_recurring_bookings),
        interval=datetime.timedelta(
            minutes=settings.RECURRING_BOOKING_INTERVAL_MINUTES,
        ),
        first=60,
        name="recurring_booking_check"
    )
    logger.info("Задача для обработки регулярных записей добавлена в очередь.")

    if settings.BACKUP_ENABLED:
        job_queue.run_daily(
            observed_job(scheduler_service.backup_database),
            time=datetime.time(
                hour=settings.BACKUP_HOUR,
                minute=settings.BACKUP_MINUTE,
                tzinfo=DEFAULT_TIMEZONE,
            ),
            name="database_backup",
        )
        if settings.BACKUP_ON_STARTUP:
            job_queue.run_once(
                observed_job(scheduler_service.backup_database),
                when=30,
                name="database_backup_on_startup",
            )
        logger.info("Автоматическое резервное копирование базы запланировано.")

    application.bot_data['start_bot_func'] = start_handlers.start_bot

    # --- Диалоги и обработчики ---
    conv_handler = build_conversation_handler()

    application.add_handler(conv_handler)
    application.add_handler(
        CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart)
    )

    application.add_handler(CommandHandler('my_id', start_handlers.get_my_id))
    application.add_handler(CommandHandler('ping', start_handlers.ping_handler))

    application.add_error_handler(start_handlers.error_handler)
    application.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND,
        start_handlers.recover_conversation_after_restart,
    ))

    logger.info("Обработчики добавлены.")
    logger.info("Бот запускается в режиме опроса (polling)...")

    try:
        application.run_polling()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот останавливается.")
    finally:
        logger.info("Бот остановлен.")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
