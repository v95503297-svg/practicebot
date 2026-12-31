import logging
import time
from datetime import timedelta
from telegram import Update
from telegram.ext import ContextTypes
from telegram.error import TelegramError

# --- ИЗМЕНЕНО ---
from .. import texts
from .. import bot_keyboards as keyboards
from .states import State
from . import common_utils
from .constants import UD_NAME
from ..config import settings
from ..admin_alerts import ACTION_ERROR_GAP_SECONDS, callback_origin, reserve_error_notice
from ..telegram_polling import polling_failure


logger = logging.getLogger(__name__)


@common_utils.load_user_data
async def start_bot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    """Обрабатывает команду /start и перезапуск бота."""
    chat_id = update.effective_chat.id
    common_utils.clear_user_conversation_data(context, chat_id)
    logger.info(f"Пользователь {chat_id} запустил/перезапустил бота.")
    user_name = context.user_data.get(UD_NAME)
    greeting = (
        texts.MSG_WELCOME_BACK.format(name=user_name)
        if user_name
        else texts.SHORT_PRIVACY_WARNING
    )
    await update.message.reply_text(
        greeting,
        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
    )
    return State.CHOOSING


@common_utils.load_user_data
async def start_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    """Обрабатывает выбор пользователя в главном меню."""
    from . import appointment_handlers, subscription_handlers
    from .user_profile_handlers import _display_user_info_menu

    if not (update.message and update.message.text):
        await update.message.reply_text(texts.MSG_CHOOSE_OPTION_FROM_MENU, reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING

    # Главное меню является безопасной точкой синхронизации после обновления:
    # удаляем только временные данные сценария, сохраняя профиль пользователя.
    text = texts.LEGACY_MAIN_MENU_ROUTES.get(
        update.message.text,
        update.message.text,
    )
    common_utils.clear_user_conversation_data(context)
    if text == texts.BOOK_SESSION_TEXT:
        return await show_booking_menu(update, context)
    elif text == texts.SINGLE_BOOKING_TEXT:
        return await appointment_handlers.initiate_date_selection_for_booking(
            update,
            context,
        )
    elif text == texts.VIEW_SESSIONS_TEXT:
        return await appointment_handlers.handle_check_sessions(
            update,
            context,
            from_submenu=False,
        )
    elif text == texts.CANCEL_SESSION_TEXT:
        return await appointment_handlers.initiate_cancel_flow(update, context)
    elif text == texts.MANAGE_SUBSCRIPTION_TEXT:
        return await subscription_handlers.handle_subscription_menu(update, context)
    elif text == texts.SET_REMINDER_TEXT:
        return await appointment_handlers.prompt_for_reminder_hours(update, context)
    elif text == texts.MANAGE_APPOINTMENTS_TEXT:
        # Поддержка кнопки из старой версии меню после обновления бота.
        await update.message.reply_text(texts.MSG_CHOOSE_ACTION,
                                        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING
    elif text == texts.PROFILE_MENU_TEXT:
        return await _display_user_info_menu(update, context)
    elif text == texts.THERAPY_MENU_TEXT:
        from .therapy_goal_handlers import show_menu
        return await show_menu(update, context)
    elif text == texts.PROFILE_SETTINGS_TEXT:
        from .profile_edit_handlers import show_settings
        return await show_settings(update, context)
    elif text == texts.CONTACT_MENU_TEXT:
        from .therapist_handlers import show_therapist_contact_menu
        return await show_therapist_contact_menu(update, context)
    elif text in (texts.LEGACY_CONTACT_MENU_TEXT, texts.BOT_CONTACT_BUTTON_TEXT_FINAL):
        from .feedback_handlers import show_contact_menu
        return await show_contact_menu(update, context)
    else:
        await update.message.reply_text(
            texts.MSG_CHOOSE_OPTION_FROM_MENU,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
        return State.CHOOSING


async def show_booking_menu(update, context) -> State:
    common_utils.clear_user_conversation_data(context)
    text = ("✍️ Записаться\n\n"
            "Обычная запись — одна встреча.\n"
            "Регулярная — встречи по расписанию. Здесь же можно изменить расписание.")
    await update.effective_message.reply_text(
        text, entities=common_utils.heading_entities(text), reply_markup=keyboards.booking_menu_keyboard(),
    )
    return State.BOOKING_MENU


async def handle_booking_menu_choice(update, context) -> State:
    if update.message and update.message.text == texts.BACK_BUTTON_TEXT:
        return await common_utils.show_main_menu(update, context)
    return await show_booking_menu(update, context)


@common_utils.load_user_data
async def recover_conversation_after_restart(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
) -> State:
    """Восстанавливает главное меню, если состояние диалога потеряно при рестарте."""
    common_utils.clear_user_conversation_data(context)
    if update.message:
        await update.message.reply_text(
            texts.MSG_MENU_RESTORED_AFTER_RESTART,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
    return State.CHOOSING


async def recover_stale_callback_after_restart(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
) -> State:
    """Закрывает устаревшую inline-кнопку и возвращает актуальное меню."""
    query = update.callback_query
    if not query:
        return State.CHOOSING
    common_utils.clear_user_conversation_data(context)
    try:
        await query.answer()
    except TelegramError:
        # Telegram перестаёт принимать answer для слишком старых callback query,
        # но меню всё равно можно восстановить следующим сообщением.
        logger.debug("Не удалось подтвердить устаревшую callback-кнопку.")
    query_message = getattr(query, "message", None)
    if ((query_message is not None and getattr(query_message, "is_accessible", True))
            or getattr(query, "inline_message_id", None)):
        try:
            await query.edit_message_text(texts.MSG_MENU_RESTORED_AFTER_RESTART)
        except TelegramError:
            logger.debug("Не удалось изменить сообщение с устаревшей кнопкой.")
    if update.effective_chat:
        await context.bot.send_message(
            update.effective_chat.id,
            texts.MSG_CHOOSE_OPTION_FROM_MENU,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
    return State.CHOOSING


async def recover_expired_action(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        query_answered: bool = False,
        message: str = texts.MSG_ACTION_EXPIRED,
) -> State:
    """Отклоняет повторно нажатую или подменённую опасную кнопку."""
    query = update.callback_query
    if not query:
        return State.CHOOSING
    common_utils.clear_user_conversation_data(context)
    if not query_answered:
        try:
            await query.answer(message, show_alert=True)
        except TelegramError:
            logger.debug("Не удалось подтвердить просроченную опасную кнопку.")
    query_message = getattr(query, "message", None)
    if ((query_message is not None and getattr(query_message, "is_accessible", True))
            or getattr(query, "inline_message_id", None)):
        try:
            await query.edit_message_text(message)
        except TelegramError:
            logger.debug("Не удалось изменить сообщение с просроченной кнопкой.")
    if update.effective_chat:
        await context.bot.send_message(
            update.effective_chat.id,
            texts.MSG_CHOOSE_OPTION_FROM_MENU,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
    return State.CHOOSING


async def ping_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обрабатывает команду /ping для проверки работоспособности."""
    logger.info(f"Получена команда /ping от пользователя {update.effective_chat.id}")
    await update.message.reply_text("Pong!")


def _failure_origin(error, job):
    """Use code identities only. Job names and Telegram payloads may identify a client."""
    callback = getattr(job, "callback", None)
    if callable(callback):
        return callback_origin(callback)
    routed = getattr(error, "_appointment_action_origin", None)
    if routed is not None:
        return routed
    origin = None
    frame = getattr(error, "__traceback__", None)
    while frame is not None:
        module = frame.tb_frame.f_globals.get("__name__", "")
        if module.startswith("appointment_bot.handlers."):
            origin = (module, frame.tb_frame.f_code.co_qualname)
        frame = frame.tb_next
    return origin


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Distinguish action/job failures from transient Telegram polling outages."""
    error_name = type(context.error).__name__ if context.error else "UnknownError"
    failure = polling_failure(context.error)
    if isinstance(update, Update):
        source = "action"
        description = "при выполнении действия клиента"
    elif getattr(context, "job", None) is not None:
        source = "job"
        description = "в фоновой задаче"
    elif failure is not None:
        source = "polling"
        description = "при получении сообщений из Telegram"
    else:
        source = "internal"
        description = "во внутренней работе бота"

    polling_outage = source == "polling" and failure.transient
    if source == "polling":
        # No exception text/URL: transport exceptions may contain bot tokens.
        cause = context.error.__cause__
        log = logger.warning if polling_outage else logger.error
        log(
            "Сбой опроса Telegram: %s; причина=%s; подряд=%s; длительность=%.0f с.",
            error_name, type(cause).__name__ if cause is not None else "unknown",
            failure.count, failure.duration,
        )
    else:
        logger.error("Произошла ошибка %s:", description, exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Произошла непредвиденная ошибка. Мы уже работаем над ее исправлением."
            )
        except TelegramError as e:
            logger.error("Не удалось сообщить пользователю об ошибке: %s", type(e).__name__)

    if not settings.MONITORING_NOTIFY_ADMIN or not settings.NOTIFY_USER_ID:
        return

    job = getattr(context, "job", None) if source == "job" else None
    origin = None if source == "polling" else _failure_origin(context.error, job)
    notification_key = (source, origin, "transport" if polling_outage else error_name)
    interval = getattr(getattr(job, "trigger", None), "interval", None)
    max_gap = ACTION_ERROR_GAP_SECONDS
    if isinstance(interval, timedelta) and interval.total_seconds() > 0:
        seconds = interval.total_seconds()
        max_gap = seconds + min(30, seconds / 2)
    episodes = context.application.bot_data.setdefault("error_notification_episodes", {})
    now = time.monotonic()
    episode = reserve_error_notice(episodes, notification_key, now, settings.ERROR_NOTIFICATION_COOLDOWN_SECONDS,
                                   max_gap=max_gap, polling=failure if source == "polling" else None)
    if episode is None:
        return

    if polling_outage:
        message = (
            f"⚠️ Сбои связи при получении сообщений из Telegram продолжаются не менее 5 минут ({error_name}). "
            "Бот автоматически повторяет подключение. Подробности в журнале сервера."
        )
    else:
        message = f"❗️ Не менее 5 минут повторяется ошибка {description} ({error_name}). Подробности в журнале сервера."

    try:
        await context.bot.send_message(
            settings.NOTIFY_USER_ID,
            message,
        )
    except TelegramError as e:
        logger.error("Не удалось уведомить администратора об ошибке: %s", type(e).__name__)
        # Do not lose an undelivered alert for the entire cooldown. Reserve before
        # awaiting to prevent parallel duplicate sends; retry only on another error.
        episode.announced = False
        episode.next_send = time.monotonic() + min(30, settings.ERROR_NOTIFICATION_COOLDOWN_SECONDS)


async def unknown_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отвечает на любую неизвестную текстовую команду."""
    await update.message.reply_text("Извините, я не распознал вашу команду. Пожалуйста, используйте кнопки меню.")


async def get_my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Отправляет пользователю его Telegram ID."""
    await update.message.reply_text(f"Ваш Telegram ID: `{update.effective_chat.id}`", parse_mode='MarkdownV2')
