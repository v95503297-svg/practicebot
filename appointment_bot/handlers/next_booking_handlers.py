"""Private opt-out/timing settings and safe navigation from a delivered nudge."""

from ..config import SCHEDULE_LABEL
import logging
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, MessageHandler, filters

from .. import texts
from ..next_booking_reminders import DELAYS, delay_label, read_preference, set_preference
from ..repositories import DatabaseOperationError
from . import common_utils, constants as c
from .profile_edit_handlers import _database, show_settings
from .states import State

logger = logging.getLogger(__name__)
UNAVAILABLE = "Не удалось прочитать или сохранить настройку. Попробуйте позже."
EXPLANATION = (
    "Напомню один раз после завершившейся сессии, если нет следующей записи и регулярного расписания.\n\n"
    f"Выберите задержку. С 21:00 до 09:00 сообщение ждёт утра: по вашему поясу, а если он не выбран — по {SCHEDULE_LABEL}."
)


def entry_handlers():
    return [MessageHandler(filters.Text([texts.NEXT_BOOKING_REMINDER_TEXT,
                                        texts.LEGACY_NEXT_BOOKING_REMINDER_TEXT]), show_preferences),
            CallbackQueryHandler(handle_callback, pattern=r"^next_booking:")]


def state_handlers():
    return {State.NEXT_BOOKING_REMINDER: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)]}


async def _display(update, context, text, rows):
    message = update.effective_message
    if update.callback_query and message is not None and getattr(message, "is_accessible", True):
        try:
            await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=None)
            return
        except TelegramError as error:
            logger.debug("next_booking_screen_edit_failed error_type=%s", type(error).__name__)
    await context.bot.send_message(update.effective_chat.id, text, reply_markup=InlineKeyboardMarkup(rows),
                                   parse_mode=None, protect_content=True)


async def _show(update, context, note=""):
    context.user_data.pop(c.UD_NEXT_BOOKING_REMINDER, None)
    rows = []
    try:
        db = _database(context)
        pref = read_preference(db, update.effective_user.id) if db is not None else None
        if db is None:
            raise DatabaseOperationError(UNAVAILABLE)
        if pref is None:
            text = "Сначала создайте профиль: укажите имя при записи или в «Моих настройках»."
        else:
            hours, profile = pref
            token = secrets.token_hex(4)
            context.user_data[c.UD_NEXT_BOOKING_REMINDER] = dict(
                token=token, profile=profile, hours=hours, expires=time.monotonic() + 600,
            )
            text = (f"{texts.NEXT_BOOKING_REMINDER_TEXT}\n\nСейчас: {delay_label(hours)}.\n\n" + EXPLANATION)
            for value, label in list(DELAYS.items()) + [(None, "Выключить")]:
                label = ("✓ " if hours == value else "") + label
                rows.append([Button(label, callback_data=f"next_booking:{token}:set:{value or 'off'}")])
    except (SQLAlchemyError, DatabaseOperationError) as error:
        logger.warning("next_booking_preferences_unavailable error_type=%s", type(error).__name__)
        text = UNAVAILABLE
    rows.append([Button("⬅️ К напоминаниям", callback_data="next_booking:reminders")])
    await _display(update, context, (note + "\n\n" if note else "") + text, rows)
    return State.NEXT_BOOKING_REMINDER


async def show_preferences(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context)
    await context.bot.send_message(update.effective_chat.id, texts.NEXT_BOOKING_REMINDER_TEXT,
                                   reply_markup=ReplyKeyboardRemove())
    return await _show(update, context)


async def _return_to_reminders(update, context):
    from .reminder_handlers import prompt_for_reminder_hours
    common_utils.clear_user_conversation_data(context)
    db = _database(context)
    if db is None:
        return await show_settings(update, context)
    return await prompt_for_reminder_hours(update, context, db=db)


@common_utils.load_user_data
async def _begin_booking(update, context, *, regular):
    common_utils.clear_user_conversation_data(context)
    message = update.effective_message
    if message is None or not getattr(message, "is_accessible", True):
        return await common_utils.show_main_menu(update, context)
    if regular:
        await context.bot.send_message(update.effective_chat.id, texts.MANAGE_SUBSCRIPTION_TEXT,
                                       reply_markup=ReplyKeyboardRemove())
        from .subscription_handlers import initiate_subscription_creation
        return await initiate_subscription_creation(update, context)
    from .booking_handlers import initiate_date_selection_for_booking
    return await initiate_date_selection_for_booking(update, context)


async def handle_callback(update, context):
    if not await common_utils.require_private_chat(update) or update.callback_query is None:
        return None
    query = update.callback_query
    await common_utils.answer_callback_safely(query)
    if query.data == "next_booking:settings":
        return await show_settings(update, context)
    if query.data == "next_booking:reminders":
        return await _return_to_reminders(update, context)
    if query.data in ("next_booking:book", "next_booking:regular"):
        return await _begin_booking(update, context, regular=query.data.endswith(":regular"))
    match = re.fullmatch(r"next_booking:([0-9a-f]{8}):set:(12|24|48|72|168|off)", query.data or "")
    view = context.user_data.get(c.UD_NEXT_BOOKING_REMINDER)
    if (match is None or not isinstance(view, dict) or view.get("token") != match[1]
            or view.get("expires", 0) <= time.monotonic()):
        common_utils.clear_user_conversation_data(context)
        return await _show(update, context, "Эта кнопка устарела. Выберите настройку заново.")
    context.user_data.pop(c.UD_NEXT_BOOKING_REMINDER, None)
    try:
        saved = set_preference(_database(context), update.effective_user.id,
            None if match[2] == "off" else int(match[2]), expected_profile=view["profile"], expected_hours=view["hours"])
        note = "✅ Настройка сохранена." if saved else "Настройка уже изменилась. Проверьте актуальный выбор."
    except (SQLAlchemyError, DatabaseOperationError) as error:
        logger.warning("next_booking_preferences_save_failed error_type=%s", type(error).__name__)
        note = UNAVAILABLE
    return await _show(update, context, note)


async def handle_text(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    if update.effective_message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await _return_to_reminders(update, context)
    return await _show(update, context, "Выберите срок кнопкой ниже.")
