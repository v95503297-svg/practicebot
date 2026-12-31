"""Общий раздел напоминаний и два независимых редактора перед встречей."""

import logging
import secrets

from dependency_injector.wiring import Provide, inject
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .. import bot_keyboards as keyboards
from .. import texts
from ..containers import Container
from ..database import Database
from ..repositories import DatabaseOperationError
from ..session_reminder_preferences import read as _current_reminders, set_interval as _update_user_reminder_hours
from ..reminder_settings import FIFTEEN_MINUTES_HOURS, format_reminder
from . import common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)


async def _send_screen(update, context, text, markup=None):
    """Недоступное старое сообщение не мешает открыть актуальный экран."""
    entities = common_utils.heading_entities(text) if "\n" in text else None
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=markup, entities=entities)
            return
        except (TelegramError, TypeError):
            logger.debug("Не удалось отредактировать старый экран напоминаний.")
    if update.effective_message is not None:
        await update.effective_message.reply_text(text, reply_markup=markup, entities=entities)
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=text, reply_markup=markup, entities=entities,
        )


async def _return_to_settings(update, context):
    from .profile_edit_handlers import show_settings
    context.user_data.pop(c.UD_REMINDER_SETTINGS, None)
    return await show_settings(update, context)


async def _show_settings(update, context, db, *, slot=None, section=None, notice=None):
    context.user_data.pop(c.UD_REMINDER_SETTINGS, None)
    try:
        current = _current_reminders(db, update.effective_chat.id)
    except DatabaseOperationError:
        await _send_screen(update, context, texts.MSG_REMINDER_DB_ERROR)
        return await common_utils.show_main_menu(update, context)
    if current is None:
        await _send_screen(update, context, texts.MSG_ERROR_CRITICAL_NO_USER_NAME)
        return await common_utils.show_main_menu(update, context)

    token = secrets.token_hex(4)
    if slot is not None:
        section = "session"
        current_description = format_reminder(current[slot - 1]).rstrip(".")
        text = (f"🔔 Напоминание {slot} перед сессией\nСейчас: {current_description}.\n\n"
                + texts.MSG_ASK_REMINDER_HOURS)
        markup = keyboards.reminder_hours_keyboard(slot, token, current=current[slot - 1])
    elif section == "session":
        text = texts.SESSION_REMINDERS_TEXT + "\n\n" + texts.MSG_SESSION_REMINDERS
        markup = keyboards.session_reminders_keyboard(*current[:2], token)
    else:
        text = "🔔 Напоминания\n\n" + texts.MSG_CHOOSE_REMINDER
        markup = keyboards.reminders_keyboard(token)
    if notice:
        text = notice + "\n\n" + text
    await _send_screen(update, context, text, markup)
    context.user_data[c.UD_REMINDER_SETTINGS] = {"token": token, "slot": slot, "section": section,
        "expected": (current.generation, current[slot - 1]) if slot else None}
    return State.SETTING_REMINDER


async def _go_back(update, context, db):
    view = context.user_data.get(c.UD_REMINDER_SETTINGS)
    if not isinstance(view, dict):
        return await _return_to_settings(update, context)
    if view.get("slot") in (1, 2):
        return await _show_settings(update, context, db, section="session")
    if view.get("section") == "session":
        return await _show_settings(update, context, db)
    return await _return_to_settings(update, context)


async def _save_selection(update, context, db, slot, hours):
    expected = context.user_data[c.UD_REMINDER_SETTINGS].get("expected")
    if expected is None:
        return await _show_settings(update, context, db, slot=slot, notice=texts.MSG_STALE_REMINDER)
    try:
        updated = _update_user_reminder_hours(db, update.effective_chat.id, hours, slot=slot,
                                              expected=expected)
    except ValueError as error:
        return await _show_settings(update, context, db, slot=slot, notice=str(error))
    except DatabaseOperationError:
        return await _show_settings(update, context, db, slot=slot, notice=texts.MSG_REMINDER_DB_ERROR)
    if not updated:
        context.user_data.pop(c.UD_REMINDER_SETTINGS, None)
        await _send_screen(update, context, texts.MSG_ERROR_CRITICAL_NO_USER_NAME)
        return await common_utils.show_main_menu(update, context)
    notice = (f"✅ Напоминание {slot} выключено." if hours is None
              else f"✅ Напоминание {slot}: {format_reminder(hours)} до сессии.")
    return await _show_settings(update, context, db, section="session", notice=notice)


@inject
async def prompt_for_reminder_hours(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
) -> State:
    if not ((update.message or update.callback_query) and update.effective_chat):
        return State.CHOOSING
    if not await common_utils.require_private_chat(update):
        return None
    return await _show_settings(update, context, db)


@inject
async def handle_reminder_hour_selection(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
) -> State:
    query = update.callback_query
    if not (query and query.data and query.message and update.effective_chat):
        return State.CHOOSING
    try:
        await query.answer()
    except TelegramError:
        logger.debug("Не удалось подтвердить устаревшую кнопку напоминаний.")
    # Старый «Назад» тоже открывает актуальный родительский экран.
    if query.data == "set_reminder:back":
        await _send_screen(update, context, texts.MSG_ACTION_CANCELED)
        return await _return_to_settings(update, context)

    view = context.user_data.get(c.UD_REMINDER_SETTINGS)
    parts = query.data.split(":")
    if (not isinstance(view, dict) or len(parts) not in (3, 4)
            or parts[0] != "reminder" or parts[1] != view.get("token")):
        return await _show_settings(update, context, db, notice=texts.MSG_STALE_REMINDER)
    slot = view.get("slot")
    section = view.get("section")
    action = parts[2:]
    if action == ["back"]:
        return await _go_back(update, context, db)
    if slot is None and section is None and action == ["open", "session"]:
        return await _show_settings(update, context, db, section="session")
    if slot is None and section == "session" and action in (["open", "1"], ["open", "2"]):
        return await _show_settings(update, context, db, slot=int(action[1]))
    if slot is None and section is None and action == ["open", "next"]:
        from .next_booking_handlers import show_preferences
        return await show_preferences(update, context)
    if slot is None and section is None and action in (["open", "goals"], ["open", "practices"]):
        from .therapy_goal_handlers import open_preferences
        return await open_preferences(update, context, from_reminders=True, kind=action[1])
    if slot is None and section is None and action == ["off_all"]:
        from .client_data_handlers import show_confirmation
        return await show_confirmation(update, context, "reminders")
    if slot in (1, 2):
        if action == ["off"]:
            return await _save_selection(update, context, db, slot, None)
        if action == ["minutes", "15"]:
            return await _save_selection(update, context, db, slot, FIFTEEN_MINUTES_HOURS)
        if len(action) == 2 and action[0] == "hours" and action[1].isdecimal():
            # Limit before int conversion: callback_data is untrusted input.
            if len(action[1]) <= 2 and 1 <= int(action[1]) <= 24:
                return await _save_selection(update, context, db, slot, int(action[1]))
            return await _show_settings(update, context, db, slot=slot,
                                        notice=texts.MSG_INVALID_REMINDER_HOURS)
    return await _show_settings(update, context, db, notice=texts.MSG_STALE_REMINDER)


@inject
async def handle_reminder_hour_text_input(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
) -> State:
    if not (update.message and update.message.text and update.effective_chat):
        return State.SETTING_REMINDER
    value = update.message.text.strip()
    if value in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await _go_back(update, context, db)
    view = context.user_data.get(c.UD_REMINDER_SETTINGS)
    slot = view.get("slot") if isinstance(view, dict) else None
    if slot not in (1, 2):
        section = view.get("section") if isinstance(view, dict) else None
        return await _show_settings(update, context, db, section=section)
    if not value.isdecimal() or len(value) > 2 or not 1 <= int(value) <= 24:
        return await _show_settings(update, context, db, slot=slot,
                                    notice=texts.MSG_INVALID_REMINDER_HOURS)
    return await _save_selection(update, context, db, slot, int(value))
