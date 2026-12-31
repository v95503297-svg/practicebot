"""Private profile navigation and a fresh, read-only settings overview."""

import datetime as dt
import logging

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from telegram import Update
from telegram.ext import ContextTypes

from .. import bot_keyboards as keyboards, goal_reminders, texts
from ..booking_presentation import schedule_timezone_phrase
from ..client_timezones import parse_saved_timezone, timezone_label
from ..config import DEFAULT_TIMEZONE
from ..database_models import (
    Client, ClientSessionLink, GoalReminderPreference, MeetingHistoryProfile,
    PracticeReminderPreference, RecurringBooking, RecurringPause,
)
from ..recurrence import format_schedule
from ..reminder_settings import format_reminder
from ..next_booking_reminders import delay_label
from ..repositories import DatabaseOperationError
from . import common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
SETTINGS_UNAVAILABLE = "Не удалось загрузить настройки. Попробуйте открыть их позже."


async def _send_profile_screen(update, context, text, keyboard):
    """A removed callback message must not prevent private menu recovery."""
    options = dict(reply_markup=keyboard, parse_mode=None, protect_content=True,
                   disable_web_page_preview=True)
    if text.startswith((texts.PROFILE_MENU_TEXT, texts.PROFILE_SETTINGS_TEXT)):
        options["entities"] = common_utils.heading_entities(text)
    message = update.effective_message
    if message is not None and callable(getattr(message, "reply_text", None)):
        await message.reply_text(text, **options)
    else:
        await context.bot.send_message(chat_id=update.effective_chat.id, text=text, **options)


async def _display_user_info_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    """Stable legacy entry point for the profile root; no registration or DB read."""
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context)
    await _send_profile_screen(update, context,
        "👤 Мой профиль\n\n"
        "⚙️ Мои настройки — напоминания, часовой пояс, видеосессия и личные данные.\n\n"
        "📊 Статистика встреч — итоги за выбранный период.",
        keyboards.profile_menu_keyboard(),
    )
    return State.PROFILE_MENU


def _database(context):
    bot_data = getattr(context, "bot_data", {})
    db = bot_data.get("db")
    if db is not None:
        return db
    container = bot_data.get("di_container")
    return container.db() if container is not None else None


def _therapy_reminder_summary(mask, minute, current_profile, zone):
    """Read-only status; stale profile settings must not look enabled or disabled."""
    if mask is None:
        return "выключены"
    if (not current_profile or type(mask) is not int or not 0 <= mask <= goal_reminders.ALL_DAYS_MASK
            or type(minute) is not int or not 0 <= minute < 1440):
        return "не удалось прочитать настройку; откройте «Напоминания»"
    if mask == 0:
        return "выключены"
    if zone is None:
        return "включены, но нужно заново выбрать часовой пояс"
    return f"включены — {goal_reminders.format_schedule(mask, minute)} ({timezone_label(zone)})"


def _settings_snapshot(db, chat_id):
    """Never select the invitation URL or pause journal, and never query Calendar."""
    with db.get_session() as session:
        # Each joined table has a unique chat_id. Read one fresh settings row;
        # the link stays a SQL boolean and private journals never leave SQLite.
        client = session.execute(select(
            Client.name, Client.telegram_contact, Client.timezone_name,
            Client.reminder_hours, Client.second_reminder_hours, Client.next_booking_hours,
            RecurringBooking.id.label("rule_id"), RecurringBooking.day_of_week, RecurringBooking.time,
            RecurringBooking.interval_weeks, RecurringBooking.anchor_date,
            RecurringBooking.second_day_of_week, RecurringBooking.second_time,
            (ClientSessionLink.url.is_not(None) & (ClientSessionLink.url != "")).label("has_link"),
            RecurringPause.chat_id.label("pause_chat_id"),
            RecurringPause.from_on, RecurringPause.resume_on, RecurringPause.phase,
            GoalReminderPreference.weekdays_mask.label("goal_days"),
            GoalReminderPreference.minute.label("goal_minute"),
            (GoalReminderPreference.generation == MeetingHistoryProfile.generation).label("goal_current"),
            PracticeReminderPreference.weekdays_mask.label("practice_days"),
            PracticeReminderPreference.minute.label("practice_minute"),
            (PracticeReminderPreference.generation == MeetingHistoryProfile.generation).label("practice_current"),
        ).select_from(Client).outerjoin(
            RecurringBooking, RecurringBooking.chat_id == Client.chat_id,
        ).outerjoin(
            ClientSessionLink, ClientSessionLink.chat_id == Client.chat_id,
        ).outerjoin(
            RecurringPause, RecurringPause.chat_id == Client.chat_id,
        ).outerjoin(
            MeetingHistoryProfile, MeetingHistoryProfile.chat_id == Client.chat_id,
        ).outerjoin(
            GoalReminderPreference, GoalReminderPreference.chat_id == Client.chat_id,
        ).outerjoin(
            PracticeReminderPreference, PracticeReminderPreference.chat_id == Client.chat_id,
        ).where(Client.chat_id == chat_id)).one_or_none()
        if client is None:
            return None
        zone = parse_saved_timezone(client.timezone_name)
        data = {"name": client.name, "contact": client.telegram_contact,
                "timezone": (timezone_label(zone) if zone is not None else
                             "не распознан — выберите заново в разделе «Часовой пояс»"),
                "reminders": (client.reminder_hours, client.second_reminder_hours)}
        data["next_booking"] = delay_label(client.next_booking_hours)
        data["goal_reminders"] = _therapy_reminder_summary(
            client.goal_days, client.goal_minute, client.goal_current, zone)
        data["practice_reminders"] = _therapy_reminder_summary(
            client.practice_days, client.practice_minute, client.practice_current, zone)
        try:
            data["has_schedule"] = client.rule_id is not None
            data["schedule"] = format_schedule(client) if data["has_schedule"] else "не настроена"
        except (ValueError, TypeError):
            data["schedule"] = "не удалось прочитать расписание; свяжитесь с терапевтом"
        data["has_link"] = bool(client.has_link)
        data["pause"] = None
        if client.pause_chat_id is not None:
            try:
                start, resume = dt.date.fromisoformat(client.from_on), dt.date.fromisoformat(client.resume_on)
                today = dt.datetime.now(DEFAULT_TIMEZONE).date()
                if start <= today < resume:
                    data["pause"] = (f"Пауза: с {start:%d.%m.%Y} по "
                                     f"{resume - dt.timedelta(days=1):%d.%m.%Y}. "
                                     f"Возобновление — {resume:%d.%m.%Y}.")
                elif today < start:
                    data["pause"] = f"Пауза запланирована с {start:%d.%m.%Y}; возобновление — {resume:%d.%m.%Y}."
                elif client.phase == "releasing":
                    data["pause"] = "Период паузы завершён; отмена прежних автозаписей ещё проверяется."
            except (TypeError, ValueError):
                data["pause"] = "Не удалось прочитать период паузы; свяжитесь с терапевтом."
        return data


async def show_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context, full_clear=True)
    db = _database(context)
    try:
        data = _settings_snapshot(db, update.effective_user.id) if db is not None else None
    except (SQLAlchemyError, DatabaseOperationError) as error:
        logger.warning("profile_settings_read_failed error_type=%s", type(error).__name__)
        data, db = None, None
    if db is None:
        text = texts.PROFILE_SETTINGS_TEXT + "\n\n" + SETTINGS_UNAVAILABLE
    elif data is None:
        text = (texts.PROFILE_SETTINGS_TEXT + "\n\nПрофиль пока не создан. "
                "Имя можно указать при записи или в «Моих данных».\n\n"
                "Напоминания и регулярное расписание пока не настроены.\n"
                "Видеосессия: ссылка пока не добавлена.")
    else:
        context.user_data[c.UD_NAME] = data["name"]
        context.user_data[c.UD_TELEGRAM_CONTACT] = data["contact"]
        lines = [texts.PROFILE_SETTINGS_TEXT, "", f"Имя: {data['name']}",
                 f"Контакт: {data['contact'] or 'не указан'}", "",
                 f"🌍 Ваш часовой пояс: {data['timezone']}", "", "🔔 Напоминания"]
        for slot, hours in enumerate(data["reminders"], 1):
            description = format_reminder(hours) + (" до встречи" if hours is not None else "")
            lines.append(f"Напоминание {slot}: {description}")
        lines.append(f"Напомнить записаться снова: {data['next_booking']}")
        lines += [f"🎯 О целях: {data['goal_reminders']}", f"🌱 О практиках: {data['practice_reminders']}"]
        schedule_title = "🔄 Регулярная запись"
        if data["has_schedule"]:
            schedule_title += f" ({schedule_timezone_phrase()})"
        lines += ["", schedule_title, data["schedule"]]
        if data["pause"]:
            lines.append(data["pause"])
        lines += ["", "🎥 Видеосессия: " + (
            "ссылка добавлена." if data["has_link"] else "ссылка пока не добавлена.")]
        text = "\n".join(lines)
    await _send_profile_screen(update, context, text, keyboards.info_menu_keyboard())
    return State.EDIT_INFO_MENU


async def handle_profile_menu_choice(update, context) -> State:
    if not await common_utils.require_private_chat(update):
        return None
    text = update.message.text.strip() if update.message and update.message.text else ""
    if text == texts.PROFILE_SETTINGS_TEXT:
        return await show_settings(update, context)
    if text in (texts.STATISTICS_TEXT, texts.LEGACY_STATISTICS_TEXT):
        from .statistics_handlers import show_client_statistics
        return await show_client_statistics(update, context)
    if text == texts.BACK_BUTTON_TEXT:
        return await common_utils.show_main_menu(update, context)
    return await _display_user_info_menu(update, context)


async def prompt_profile_edit(update, context, *, contact=False):
    """Shared entry for current data-menu buttons and legacy settings buttons."""
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context)
    flag = c.PD_EDITING_CONTACT_FLAG if contact else c.PD_EDITING_NAME_FLAG
    context.user_data[c.UD_PENDING_DETAILS] = {flag: True, c.PD_ACTION: c.ACTION_MANAGE_INFO}
    await _send_profile_screen(
        update, context,
        texts.MSG_ENTER_NEW_TG_CONTACT_PROMPT if contact else texts.MSG_ENTER_NEW_NAME_PROMPT,
        keyboards.contact_input_keyboard(editing=True) if contact else keyboards.back_keyboard(),
    )
    return State.TG_USERNAME_INPUT if contact else State.NAME


async def handle_edit_info_menu_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    if not await common_utils.require_private_chat(update):
        return None
    if not (update.message and update.message.text):
        return await show_settings(update, context)
    text = update.message.text.strip()
    if text == texts.EDIT_NAME_TEXT:
        return await prompt_profile_edit(update, context)
    if text == texts.EDIT_CONTACT_TEXT:
        return await prompt_profile_edit(update, context, contact=True)
    if text in (texts.MY_DATA_TEXT, texts.DELETE_ME_TEXT):
        from .client_data_handlers import show_menu
        return await show_menu(update, context)
    if text == texts.SET_REMINDER_TEXT:
        from .reminder_handlers import prompt_for_reminder_hours
        common_utils.clear_user_conversation_data(context)
        return await prompt_for_reminder_hours(update, context)
    if text == texts.CLIENT_TIMEZONE_TEXT:
        from .timezone_handlers import show_timezone
        return await show_timezone(update, context)
    if text in (texts.NEXT_BOOKING_REMINDER_TEXT, texts.LEGACY_NEXT_BOOKING_REMINDER_TEXT):
        from .next_booking_handlers import show_preferences
        return await show_preferences(update, context)
    if text in (texts.PROFILE_SUBSCRIPTION_TEXT, texts.MANAGE_SUBSCRIPTION_TEXT):
        from .subscription_handlers import handle_subscription_menu
        common_utils.clear_user_conversation_data(context)
        context.user_data[c.UD_SUBSCRIPTION_RETURN_TO] = "settings"
        return await handle_subscription_menu(update, context)
    if text == texts.SESSION_LINK_TEXT:
        from .session_link_handlers import show_session_link
        return await show_session_link(update, context)
    if text == texts.BACK_BUTTON_TEXT:
        return await _display_user_info_menu(update, context)
    if common_utils.text_is_restart_command(text):
        common_utils.clear_user_conversation_data(context, full_clear=True)
        start_bot = context.bot_data.get("start_bot_func")
        return await start_bot(update, context) if start_bot else await common_utils.show_main_menu(update, context)
    return await show_settings(update, context)
