"""Private, bounded-lifetime history views and explicit custom date selection."""

from ..config import SCHEDULE_LABEL
import hmac
import logging
import re
import secrets
import time
from datetime import datetime

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import client_statistics as history_service, statistics, texts
from ..config import DEFAULT_TIMEZONE
from ..database_models import Client
from ..google_calendar_client import CalendarServiceError
from ..repositories import DatabaseOperationError
from . import common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
TTL = 600
CALLBACK_PATTERN = r"^client_stats:"
CALENDAR_UNAVAILABLE = "⚠️ Данные истории встреч сейчас недоступны. Это не означает отсутствие записей. Откройте статистику немного позже."
ATTENDANCE_UNAVAILABLE = "⚠️ Не удалось проверить отметки пропусков. Статистика встреч сейчас недоступна."
PROFILE_UNAVAILABLE = "⚠️ Не удалось проверить профиль для истории встреч. Откройте статистику немного позже."
PRESETS = ((1, "За последний месяц"), (3, "За последние 3 месяца"),
           (6, "За последние 6 месяцев"), (12, "За последний год"))


def _has_profile(db, owner):
    """Read only the identity; statistics never register a new client."""
    with db.get_session() as session:
        return session.query(Client.chat_id).filter_by(chat_id=owner).first() is not None


def _meeting_button(data):
    return [[("meetings", "🕘 Посмотреть список встреч")]] if data.get("has_profile") else []


async def _private(update):
    user, chat = update.effective_user, update.effective_chat
    if user and chat and chat.type == "private" and user.id == chat.id and user.id > 0:
        return True
    if update.callback_query:
        await common_utils.answer_callback_safely(update.callback_query,
            "Статистика доступна только в личном чате с ботом.", show_alert=True)
    elif update.message:
        await update.message.reply_text("Личная статистика доступна только в личном чате с ботом: /stats.")
    return False


def _valid(data, actor, token=None):
    if not isinstance(data, dict) or data.get("owner") != actor or data.get("expires", 0) <= time.monotonic():
        return False
    expected = data.get("token")
    actual = expected if token is None else token
    if not (isinstance(expected, str) and isinstance(actual, str)
            and re.fullmatch(r"[0-9a-f]{16}", actual) and hmac.compare_digest(expected, actual)):
        return False
    history = data.get("history")
    return history is None or history.chat_id == actor


async def _render(update, context, text, controls, *, phase="report"):
    data = context.user_data[c.UD_CLIENT_STATISTICS]
    token = secrets.token_hex(8)
    data.update(token=token, phase=phase, actions=frozenset(action for row in controls for action, _ in row))
    keyboard = InlineKeyboardMarkup([
        [Button(label, callback_data=f"client_stats:{action}:{token}") for action, label in row]
        for row in controls
    ])
    kwargs = dict(reply_markup=keyboard, parse_mode=None, disable_web_page_preview=True)
    if update.callback_query and getattr(update.callback_query.message, "is_accessible", True):
        try:
            await update.callback_query.edit_message_text(text, **kwargs)
            return State.CLIENT_STATISTICS
        except TelegramError:
            pass  # The old Telegram message may no longer be editable.
    if update.effective_message is not None:
        await update.effective_message.reply_text(text, protect_content=True, **kwargs)
    else:
        await context.bot.send_message(update.effective_chat.id, text, protect_content=True, **kwargs)
    return State.CLIENT_STATISTICS


def _period_options(history):
    """Offer distinct date ranges; clipped presets are simply 'all time'."""
    full = history_service.preset_range(history, None)
    if full is None:
        return []
    seen, options = {full}, []
    for months, label in PRESETS:
        selection = history_service.preset_range(history, months)
        if selection not in seen:
            options.append((f"m{months}", label, selection))
            seen.add(selection)
    return [*options, ("all", "За всё время", full)]


def _period_label(history, selection):
    return next((label for _, label, dates in _period_options(history) if dates == selection),
                "За выбранные даты")


async def _period_picker(update, context):
    data = context.user_data[c.UD_CLIENT_STATISTICS]
    history = data["history"]
    text = (f"📅 Выбрать период\n\nИстория доступна с {history.first_date:%d.%m.%Y}.\n"
            f"Готовые периоды заканчиваются сегодня. Даты — по {SCHEDULE_LABEL}.")
    options = _period_options(history)
    controls = [[(action, ("✓ " if dates == data["selection"] else "") + label)]
                for action, label, dates in options]
    custom = ("" if any(dates == data["selection"] for _, _, dates in options) else "✓ ")
    controls += [[("custom", custom + "Указать даты самостоятельно")], [("report", "⬅️ К статистике")]]
    return await _render(update, context, text, controls, phase="periods")


async def _report(update, context, selection=None):
    data = context.user_data[c.UD_CLIENT_STATISTICS]
    history = data["history"]
    data.pop("draft_start", None)
    if history.first_date is None:
        text = texts.STATISTICS_TEXT + "\n\nПока нет прошедших записей в календаре для подсчёта."
        if history.skipped:
            text += f"\n⚠️ Записей с неполными данными, не вошедших в подсчёт: {history.skipped}."
        return await _render(update, context, text,
                             [*_meeting_button(data), [("profile", "⬅️ В мой профиль")]])
    start, end = selection or data["selection"]
    summary = history_service.summarize(history, start, end)
    data["selection"] = (start, end)
    lines = [texts.STATISTICS_TEXT, "", _period_label(history, (start, end)),
             f"{start:%d.%m.%Y} — {end:%d.%m.%Y} · {SCHEDULE_LABEL}", ""]
    if (start, end) == history_service.preset_range(history, None) == history_service.preset_range(history, 1):
        lines += [f"Пока показываем все встречи — с {history.first_date:%d.%m.%Y}.", ""]
    total = summary.past_count + summary.no_show_count
    if total:
        lines.append(f"Записей в календаре: {total}")
        if summary.no_show_count:
            lines.append(f"Из них отмечено пропусков: {summary.no_show_count}")
    else:
        lines.append("За эти даты встреч нет. Выберите другой период.")
    if history.skipped:
        lines += ["", f"⚠️ Записей с неполными данными в истории: {history.skipped}; они не учтены."]
    if history.chat_id in statistics.excluded_statistics_chat_ids():
        lines += ["", "Тестовый аккаунт: не учитывается в общей статистике."]
    lines += ["", "По прошедшим записям календаря, без отменённых и удалённых. "
              "Запись не подтверждает посещение."]
    return await _render(update, context, "\n".join(lines),
                         [[("periods", "📅 Выбрать другой период")], *_meeting_button(data),
                          [("profile", "⬅️ В мой профиль")]])


async def show_client_statistics(update, context):
    if not update.message or not await _private(update):
        return None
    common_utils.clear_user_conversation_data(context)
    # Retire the profile/legacy reply keyboard before showing period controls.
    await update.message.reply_text(texts.STATISTICS_TEXT, reply_markup=ReplyKeyboardRemove())
    data = {"owner": update.effective_user.id, "history": None, "expires": time.monotonic() + TTL}
    context.user_data[c.UD_CLIENT_STATISTICS] = data
    try:
        history = await history_service.load_history(context.bot_data["db"], data["owner"], datetime.now(DEFAULT_TIMEZONE))
    except CalendarServiceError:
        logger.warning("client_statistics_history_unavailable")
        return await _render(update, context, CALENDAR_UNAVAILABLE, [[("profile", "⬅️ В мой профиль")]], phase="unavailable")
    except DatabaseOperationError:
        logger.warning("client_statistics_attendance_unavailable")
        return await _render(update, context, ATTENDANCE_UNAVAILABLE, [[("profile", "⬅️ В мой профиль")]], phase="unavailable")
    try:
        data["has_profile"] = _has_profile(context.bot_data["db"], data["owner"])
    except (DatabaseOperationError, SQLAlchemyError):
        logger.warning("client_statistics_profile_unavailable")
        return await _render(update, context, PROFILE_UNAVAILABLE, [[("profile", "⬅️ В мой профиль")]], phase="unavailable")
    data["history"] = history
    data["selection"] = history_service.preset_range(history, 1)
    return await _report(update, context)


async def _profile(update, context):
    from .profile_edit_handlers import _display_user_info_menu
    common_utils.clear_user_conversation_data(context)
    return await _display_user_info_menu(update, context)


async def _date_prompt(update, context, *, first):
    data = context.user_data[c.UD_CLIENT_STATISTICS]
    history = data["history"]
    if first:
        data.pop("draft_start", None)
    label = "начала" if first else "окончания"
    minimum = history.first_date if first else data["draft_start"]
    text = (f"📅 Указать свои даты · шаг {1 if first else 2} из 2\n\nВведите дату {label}: ДД.ММ.ГГГГ.\n"
            f"Доступные даты: {minimum:%d.%m.%Y} — {history.as_of:%d.%m.%Y} · {SCHEDULE_LABEL}.")
    if not first:
        text += f"\nДата начала: {data['draft_start']:%d.%m.%Y}. Дата окончания включается в период."
    controls = ([] if first else [[("today", "По сегодня")]])
    controls += [[("report", "⬅️ К статистике")]]
    return await _render(update, context, text, controls, phase="start" if first else "end")


async def handle_period(update, context):
    if not await _private(update):
        return None
    query = update.callback_query
    if not query or not query.message:
        return None
    parts = (query.data or "").split(":")
    data = context.user_data.get(c.UD_CLIENT_STATISTICS)
    if (len(parts) != 3 or not _valid(data, update.effective_user.id, parts[2])
            or parts[1] not in data.get("actions", ())):
        await common_utils.answer_callback_safely(query, "Экран устарел. Откройте статистику заново: /stats.", show_alert=True)
        return None
    data.pop("token")
    await common_utils.answer_callback_safely(query)
    action = parts[1]
    if action == "profile":
        return await _profile(update, context)
    if action == "meetings":
        from .meeting_history_handlers import begin_client
        # Keep the selected report, not its active callback token, while browsing.
        # Only the navigation dictionary is mutable; History/Occurrence, date
        # tuples and actions are immutable. Do not copy every past meeting twice.
        saved = data.copy()
        saved["token"] = parts[2]
        return await begin_client(update, context, selection=data.get("selection"), statistics_return=saved)
    if action == "custom":
        return await _date_prompt(update, context, first=True)
    if action == "periods":
        return await _period_picker(update, context)
    if action == "report":
        return await _report(update, context)
    if action == "today":
        return await _report(update, context, (data["draft_start"], data["history"].as_of.date()))
    return await _report(update, context, history_service.preset_range(data["history"], None if action == "all" else int(action[1:])))


async def return_from_meetings(update, context, saved):
    """Restore the exact report while its original snapshot is still current."""
    if not await _private(update):
        return None
    if not _valid(saved, update.effective_user.id):
        return await _profile(update, context)
    common_utils.clear_user_conversation_data(context)
    context.user_data[c.UD_CLIENT_STATISTICS] = saved
    return await _report(update, context)


async def cancel(update, context):
    if not await _private(update):
        return None
    data = context.user_data.get(c.UD_CLIENT_STATISTICS)
    if _valid(data, update.effective_user.id) and data.get("phase") in ("periods", "start", "end"):
        return await _report(update, context)
    return await _profile(update, context)


async def receive_date(update, context):
    if not await _private(update) or not update.message:
        return None
    data = context.user_data.get(c.UD_CLIENT_STATISTICS)
    if not _valid(data, update.effective_user.id):
        return await _profile(update, context)
    if update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await cancel(update, context)
    if data["phase"] not in ("start", "end"):
        await update.message.reply_text("Используйте кнопки под сообщением. Для своих дат выберите «Указать даты самостоятельно» в выборе периода.")
        return State.CLIENT_STATISTICS
    try:
        day = history_service.parse_date(update.message.text)
        history = data["history"]
        if data["phase"] == "start":
            history_service.validate_period(history, day, history.as_of.date())
            data["draft_start"] = day
            return await _date_prompt(update, context, first=False)
        selection = (data["draft_start"], day)
        history_service.validate_period(history, *selection)
    except history_service.PeriodRejected as error:
        await update.message.reply_text(str(error), parse_mode=None, protect_content=True)
        return State.CLIENT_STATISTICS
    return await _report(update, context, selection)


def entry_handlers():
    return [CallbackQueryHandler(handle_period, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.CLIENT_STATISTICS: [CommandHandler("cancel", cancel),
            MessageHandler(filters.ALL & ~filters.COMMAND, receive_date)]}
