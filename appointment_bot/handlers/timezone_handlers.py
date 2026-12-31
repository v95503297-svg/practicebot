"""Explicit private timezone selection; never infer location or create a profile."""

import logging
import re
import secrets

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, MessageHandler, filters

from .. import texts
from ..booking_presentation import schedule_timezone_phrase
from ..config import DEFAULT_TIMEZONE
from ..client_timezones import (
    MOSCOW_TIMEZONE, TIMEZONE_PRESETS, TIMEZONE_PRESET_GROUPS, TIMEZONE_REPAIR_NOTICE,
    normalize_timezone, read_timezone_snapshot, set_timezone, timezone_label,
)
from ..repositories import DatabaseOperationError
from . import common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
UNAVAILABLE = "Не удалось открыть или сохранить часовой пояс. Настройка не подтверждена — попробуйте ещё раз позже."
STALE = "Эта кнопка устарела. Выберите часовой пояс на новом экране."
MISSING = "Профиль пока не создан. Сначала укажите имя при записи или в «Моих настройках»."
MANUAL_PROMPT = (
    "Напишите город из списка, пояс или смещение: Берлин, Europe/Berlin, UTC+3, UTC+05:30.\n\n"
    "Город и именованный пояс учитывают перевод часов. Смещение UTC фиксированное."
)
_PRESET_INDICES = {zone: index for index, (_label, zone) in enumerate(TIMEZONE_PRESETS)}


def entry_handlers():
    return [MessageHandler(filters.Text([texts.CLIENT_TIMEZONE_TEXT]), show_timezone),
            CallbackQueryHandler(handle_timezone_callback, pattern=r"^client_tz:")]


def state_handlers():
    return {State.CLIENT_TIMEZONE: [
        CallbackQueryHandler(handle_timezone_callback, pattern=r"^client_tz:"),
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_timezone_text),
    ]}


def _database(context):
    from .profile_edit_handlers import _database as database
    return database(context)


def _preset_page(zone):
    return next((index for index, (_label, zones) in enumerate(TIMEZONE_PRESET_GROUPS)
                 if zone in zones), 0)


def _valid_page(page):
    return type(page) is int and 0 <= page < len(TIMEZONE_PRESET_GROUPS)


def _keyboard(token=None, *, manual=False, page=0):
    rows = []
    if token is not None and not manual:
        buttons = []
        for zone in TIMEZONE_PRESET_GROUPS[page][1]:
            index = _PRESET_INDICES[zone]
            label = TIMEZONE_PRESETS[index][0]
            if zone == MOSCOW_TIMEZONE:
                rows.append([InlineKeyboardButton("Москва · СПб · Казань",
                                                  callback_data=f"client_tz:{token}:set:{index}")])
            else:
                buttons.append(InlineKeyboardButton(label, callback_data=f"client_tz:{token}:set:{index}"))
        rows.extend(buttons[index:index + 2] for index in range(0, len(buttons), 2))
        rows.append([InlineKeyboardButton(f"{label} →", callback_data=f"client_tz:{token}:page:{index}")
                     for index, (label, _zones) in enumerate(TIMEZONE_PRESET_GROUPS) if index != page])
        rows.append([InlineKeyboardButton("✏️ Ввести другой", callback_data=f"client_tz:{token}:manual")])
    elif token is not None:
        rows.append([InlineKeyboardButton("⬅️ К вариантам", callback_data=f"client_tz:{token}:choose")])
    rows.append([InlineKeyboardButton("⬅️ К настройкам", callback_data="client_tz:back")])
    return InlineKeyboardMarkup(rows)


async def _send_screen(update, context, text, keyboard):
    options = dict(reply_markup=keyboard, parse_mode=None, protect_content=True,
                   disable_web_page_preview=True)
    query = update.callback_query
    message = update.effective_message
    if query and message is not None and getattr(message, "is_accessible", True):
        try:
            await query.edit_message_text(text, reply_markup=keyboard, parse_mode=None,
                                          disable_web_page_preview=True)
            return
        except TelegramError as error:
            logger.debug("timezone_screen_edit_failed error_type=%s", type(error).__name__)
    await context.bot.send_message(chat_id=update.effective_chat.id, text=text, **options)


async def _show(update, context, *, manual=False, notice=None, page=None):
    context.user_data.pop(c.UD_CLIENT_TIMEZONE, None)
    db = _database(context)
    try:
        snapshot = read_timezone_snapshot(db, update.effective_user.id) if db is not None else None
    except (SQLAlchemyError, DatabaseOperationError) as error:
        logger.warning("timezone_read_failed error_type=%s", type(error).__name__)
        snapshot, db = None, None
    if db is None or snapshot is None:
        text = UNAVAILABLE if db is None else MISSING
        await _send_screen(update, context, text, _keyboard())
        return State.CLIENT_TIMEZONE
    zone, profile = snapshot
    if not _valid_page(page):
        page = _preset_page(zone)
    token = secrets.token_hex(4)
    context.user_data[c.UD_CLIENT_TIMEZONE] = {"token": token, "profile": profile, "page": page}
    source = schedule_timezone_phrase()
    anchored = ("Даты в календаре выбора и регулярное расписание остаются московскими.\n"
                if DEFAULT_TIMEZONE.zone == "Europe/Moscow" else
                f"Даты выбора и регулярное расписание закреплены {source}.\n")
    current = timezone_label(zone) if zone is not None else "не распознан"
    text = (f"🌍 Ваш часовой пояс\n\nСейчас: {current}.\n\n"
            f"Время при записи и в карточках: {source} и ваш часовой пояс.\n"
            + anchored +
            "Встречи не переносятся. В других разделах пояс указан отдельно. "
            "Местоположение автоматически не определяется.\n\n"
            + (MANUAL_PROMPT if manual else
               f"{TIMEZONE_PRESET_GROUPS[page][0]}\nВыберите город или введите другой часовой пояс."
               + ("\nМосква, Санкт-Петербург и Казань используют московское время (МСК)."
                  if page == 0 else "\nСезонный перевод часов учитывается на дату встречи.")))
    if zone is None:
        text = "⚠️ " + TIMEZONE_REPAIR_NOTICE + "\n\n" + text
    if notice:
        text = notice + "\n\n" + text
    await _send_screen(update, context, text, _keyboard(token, manual=manual, page=page))
    return State.CLIENT_TIMEZONE


async def show_timezone(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context)
    # Inline controls must not leave unrelated profile buttons below the input.
    await _retire_reply_keyboard(update, context)
    return await _show(update, context)


async def _retire_reply_keyboard(update, context):
    await context.bot.send_message(update.effective_chat.id, texts.CLIENT_TIMEZONE_TEXT,
                                   reply_markup=ReplyKeyboardRemove())


async def _back(update, context):
    from .profile_edit_handlers import show_settings
    return await show_settings(update, context)


async def _save(update, context, value, view):
    try:
        zone = normalize_timezone(value)
    except ValueError as error:
        return await _show(update, context, manual=True, page=view.get("page"),
                           notice="Не удалось распознать часовой пояс. " + str(error))
    # Consume before any delivery await. DB matches the original profile lifetime.
    context.user_data.pop(c.UD_CLIENT_TIMEZONE, None)
    try:
        db = _database(context)
        if db is None:
            raise DatabaseOperationError(UNAVAILABLE)
        saved = set_timezone(db, update.effective_user.id, zone, expected_profile=view["profile"])
    except (SQLAlchemyError, DatabaseOperationError) as error:
        logger.warning("timezone_save_failed error_type=%s", type(error).__name__)
        return await _show(update, context, notice=UNAVAILABLE, page=view.get("page"))
    if not saved:
        return await _show(update, context,
                           notice="Профиль изменился. Настройка не сохранена; выберите часовой пояс заново.")
    return await _show(update, context, notice=f"✅ Сохранено: {timezone_label(zone)}.")


async def handle_timezone_callback(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    query = update.callback_query
    if query is None:
        return None
    await common_utils.answer_callback_safely(query)
    if query.data == "client_tz:back":
        return await _back(update, context)
    view = context.user_data.get(c.UD_CLIENT_TIMEZONE)
    match = re.fullmatch(r"client_tz:([0-9a-f]{8}):(manual|choose|(?:set|page):[0-9]{1,2})", query.data or "")
    if (not match or not isinstance(view, dict) or match[1] != view.get("token")
            or not isinstance(view.get("profile"), str) or not _valid_page(view.get("page"))):
        common_utils.clear_user_conversation_data(context)
        await _retire_reply_keyboard(update, context)
        return await _show(update, context, notice=STALE)
    if match[2] in ("manual", "choose"):
        return await _show(update, context, manual=match[2] == "manual", page=view["page"])
    action, number = match[2].split(":")
    index = int(number)
    if action == "page":
        return await _show(update, context, page=index, notice=None if _valid_page(index) else STALE)
    if (index >= len(TIMEZONE_PRESETS)
            or TIMEZONE_PRESETS[index][1] not in TIMEZONE_PRESET_GROUPS[view["page"]][1]):
        return await _show(update, context, notice=STALE)
    return await _save(update, context, TIMEZONE_PRESETS[index][1], view)


async def handle_timezone_text(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    value = update.message.text.strip() if update.message and update.message.text else ""
    if value in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await _back(update, context)
    # Real routing intercepts these first; keep direct calls safe as well.
    if value in texts.MAIN_MENU_OPTIONS_TEXTS + texts.LEGACY_MAIN_MENU_TEXTS or common_utils.text_is_restart_command(value):
        from . import start_handlers
        return await (start_handlers.start_bot(update, context) if common_utils.text_is_restart_command(value)
                      else start_handlers.start_choice(update, context))
    view = context.user_data.get(c.UD_CLIENT_TIMEZONE)
    if not isinstance(view, dict) or not isinstance(view.get("profile"), str):
        return await _show(update, context, notice=STALE)
    return await _save(update, context, value, view)
