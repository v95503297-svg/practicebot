"""Private, read-only meeting history with scoped, short-lived navigation."""

from ..config import SCHEDULE_LABEL
import calendar
from copy import deepcopy
from datetime import date, datetime
import hmac
import logging
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import client_card, client_statistics, meeting_history, texts
from ..admin_booking import AdminBookingRejected
from ..config import DEFAULT_TIMEZONE
from ..google_calendar_client import CalendarServiceError
from ..repositories import DatabaseOperationError
from . import admin_panel_handlers as panel, common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
TTL = 600
PAGE_SIZE = 5
CALLBACK_PATTERN = r"^meeting_history:"
UNAVAILABLE = "⚠️ Не удалось прочитать историю. Это не означает отсутствие встреч. Откройте раздел позже."
INCOMPLETE = "Для старых встреч доступны только сохранившиеся сведения."
ACTORS = {"client": "клиентом", "admin": "терапевтом", "therapist": "терапевтом",
          "system": "ботом", "pause": "на время перерыва", "unknown": "автор не указан"}
STATUS = {"past": "прошедшая", "cancelled": "отменена", "no_show": "отмечен пропуск",
          "uncertain": "требует проверки", "upcoming": "предстоящая"}


def _now():
    return datetime.now(DEFAULT_TIMEZONE)


def _short(value, limit=600):
    return client_card.short(value, limit)


def _text_units(value):
    """Telegram offsets/limits must remain safe for non-BMP client text too."""
    return len(value.encode("utf-16-le", errors="replace")) // 2


def _valid(data, owner, token=None):
    if (not isinstance(data, dict) or data.get("owner") != owner
            or data.get("expires", 0) <= time.monotonic()):
        return False
    expected = data.get("token")
    actual = expected if token is None else token
    return bool(isinstance(expected, str) and isinstance(actual, str)
                and re.fullmatch(r"[0-9a-f]{16}", actual) and hmac.compare_digest(expected, actual))


async def _private(update):
    user, chat = update.effective_user, update.effective_chat
    if user and chat and chat.type == "private" and user.id == chat.id and user.id > 0:
        return True
    if update.callback_query:
        await common_utils.answer_callback_safely(update.callback_query,
            "История доступна только в личном чате с ботом.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("Откройте историю в личном чате с ботом.")
    return False


async def _access(update, context, data, *, returning=False):
    if not await _private(update):
        return False
    if data["admin"]:
        if not await panel.authorize(update):
            return False
        client_card.check_access(context.bot_data["db"], update.effective_user.id,
                                 data["chat_id"], None if returning else data["client"])
    elif data["chat_id"] != update.effective_user.id:
        return False
    return True


def _back(data):
    label = "⬅️ К карточке клиента" if data["admin"] else (
        "⬅️ К статистике" if data.get("statistics_return") else "⬅️ К предстоящим")
    return ("exit", label)


async def _render(update, context, text, controls, *, phase="list"):
    data = context.user_data[c.UD_MEETING_HISTORY]
    token = secrets.token_hex(8)
    data.update(token=token, phase=phase, actions={action for row in controls for action, _ in row})
    keyboard = InlineKeyboardMarkup([
        [Button(label, callback_data=f"meeting_history:{action}:{token}") for action, label in row]
        for row in controls])
    kwargs = dict(reply_markup=keyboard, parse_mode=None, disable_web_page_preview=True)
    query = update.callback_query
    if query and getattr(query.message, "is_accessible", True):
        try:
            await query.edit_message_text(text, **kwargs)
            return State.MEETING_HISTORY
        except TelegramError:
            pass
    if update.effective_message and getattr(update.effective_message, "is_accessible", True):
        await update.effective_message.reply_text(text, protect_content=True, **kwargs)
    else:
        await context.bot.send_message(update.effective_chat.id, text, protect_content=True, **kwargs)
    return State.MEETING_HISTORY


def _meeting_label(item):
    start = item.start.astimezone(DEFAULT_TIMEZONE)
    label = f"{start:%d.%m.%Y} · {start:%H:%M} — {STATUS.get(item.status, 'требует проверки')}"
    if item.moved:
        label += ", был перенос"
    return label


async def _list(update, context, *, offset=None):
    data = context.user_data[c.UD_MEETING_HISTORY]
    if offset is not None:
        data["offset"] = max(0, offset)
    data.pop("draft_start", None)
    selection = data.get("selection")
    kwargs = dict(now=_now(), offset=data["offset"], limit=PAGE_SIZE,
                  exceptions_only=data.get("exceptions_only", False))
    if selection:
        kwargs.update(start_date=selection[0], end_date=selection[1])
    page = meeting_history.list_meetings(context.bot_data["db"], data["chat_id"], **kwargs)
    # Deletions/changes while browsing should not leave an empty final page.
    if not page.items and data["offset"]:
        data["offset"] = 0
        return await _list(update, context)
    data.update(first_date=page.first_date, last_date=page.last_date,
                visible={f"item_{index}": item.meeting_id for index, item in enumerate(page.items)})
    lines = [texts.MEETING_HISTORY_TEXT, f"Время · {SCHEDULE_LABEL}."]
    if selection:
        lines.append(f"Период: {selection[0]:%d.%m.%Y} — {selection[1]:%d.%m.%Y}.")
    if data.get("exceptions_only"):
        lines.append("Только отмены и отмеченные пропуски.")
    if data.get("statistics_return"):
        lines.append("В списке могут быть отмены; в подсчёт статистики они не входят.")
    lines.append("")
    if page.items:
        lines.append("Нажмите на встречу, чтобы посмотреть подробности.")
    elif data.get("sync_failed"):
        lines.append("Сохранённых встреч для показа нет; загрузить календарь не удалось.")
    elif data.get("skipped"):
        lines.append("Подтверждённых данных для показа нет; часть записей не удалось распознать.")
    else:
        lines.append("За выбранный период встреч не найдено." if selection or data.get("exceptions_only")
                     else "Пока нет прошедших или отменённых встреч.")
    if data.get("sync_failed"):
        lines += ["", "⚠️ Календарь временно недоступен. Показаны ранее сохранённые сведения."]
    if data.get("skipped"):
        lines += ["", f"⚠️ Не вошло в историю записей с неполными данными: {data['skipped']}."]
    lines += ["", INCOMPLETE, "Прошедшая дата не подтверждает посещение."]
    controls = [[(f"item_{index}", _meeting_label(item))] for index, item in enumerate(page.items)]
    navigation = []
    if data["offset"]:
        navigation.append(("newer", "← Новее"))
    if page.has_more:
        navigation.append(("older", "Раньше →"))
    if navigation:
        controls.append(navigation)
    if page.first_date is not None:
        controls.append([("periods", "📅 Выбрать период")])
    if data["admin"]:
        controls.append([("exceptions", "Все встречи" if data.get("exceptions_only") else "Отмены и пропуски")])
    controls.append([_back(data)])
    return await _render(update, context, "\n".join(lines), controls)


def _detail_text(found):
    item = found.meeting
    start = item.start.astimezone(DEFAULT_TIMEZONE)
    duration = f"–{item.end.astimezone(DEFAULT_TIMEZONE):%H:%M}" if item.end else " (конец не сохранён)"
    lines = [f"📅 {start:%d.%m.%Y} · {start:%H:%M}{duration} · {SCHEDULE_LABEL}",
             f"Статус: {STATUS.get(item.status, 'требует проверки')}.",
             "Регулярная встреча." if item.recurring else "Разовая встреча."]
    if item.status == "uncertain":
        lines += ["", "Данные календаря изменились или недоступны. Это не подтверждённая отмена или пропуск."]
    if item.status == "cancelled":
        if item.actor:
            lines.append("Отменена: " + ACTORS.get(item.actor, "автор не указан") + ".")
        lines.append("Причина: " + (_short(item.reason) if item.reason else "не указана") + ".")
    changes = []
    for change in found.changes[-25:]:
        if change.action not in ("reschedule", "rescheduled", "moved", "cancel", "cancelled", "book", "booked", "booking"):
            continue
        stamp = change.created_at.astimezone(DEFAULT_TIMEZONE).strftime("%d.%m.%Y %H:%M")
        actor = ACTORS.get(change.actor, "автор не указан")
        if change.action in ("reschedule", "rescheduled", "moved"):
            dates = " → ".join(day.astimezone(DEFAULT_TIMEZONE).strftime("%d.%m.%Y %H:%M")
                               for day in (change.old_start, change.new_start) if day)
            changes.append(f"{stamp} · Перенесена {actor}.\n{dates}")
        elif change.action in ("cancel", "cancelled"):
            changes.append(f"{stamp} · Отменена {actor}.")
        else:
            changes.append(f"{stamp} · Запись создана: {actor}.")
    if changes:
        truncated = len(found.changes) > 25 or getattr(found, "truncated", False)
        # Preserve the most recent changes and state, never silently cut off a
        # recent cancellation at Telegram's message boundary.
        while changes and _text_units("\n".join([*lines, *changes])) > 3650:
            changes.pop(0)
            truncated = True
        lines += [""]
        if truncated:
            lines.append("Показаны последние изменения; более ранние не поместились в сообщение.")
        lines += changes
    return "\n".join([*lines, "", "Прошедшая дата не подтверждает посещение."])


async def _detail(update, context, meeting_id):
    data = context.user_data[c.UD_MEETING_HISTORY]
    found = meeting_history.detail(context.bot_data["db"], data["chat_id"], meeting_id, now=_now())
    text = _detail_text(found) if found else "Эта встреча больше недоступна. Вернитесь к истории."
    return await _render(update, context, text, [[("list", "⬅️ К истории")]], phase="detail")


async def _periods(update, context):
    data = context.user_data[c.UD_MEETING_HISTORY]
    data.pop("draft_start", None)
    return await _render(update, context, "📅 Период истории\n\nВыберите период по дате встречи.", [
        [("m1", "Месяц"), ("m3", "3 месяца"), ("m12", "Год")],
        [("all", "Все встречи"), ("custom", "Свои даты")], [("list", "⬅️ К истории")]], phase="periods")


async def _date_prompt(update, context, *, first):
    data = context.user_data[c.UD_MEETING_HISTORY]
    if first:
        data.pop("draft_start", None)
    start, end = data["first_date"], data["last_date"]
    text = (f"📅 Свой период\n\nВведите дату {'начала' if first else 'окончания'}: ДД.ММ.ГГГГ.\n"
            f"Доступные даты встреч: {start:%d.%m.%Y} — {end:%d.%m.%Y}.")
    if not first:
        text += f"\nНачало: {data['draft_start']:%d.%m.%Y}. Обе даты включаются в период."
    controls = [] if first else [[("custom", "Изменить дату начала")]]
    return await _render(update, context, text, [*controls, [("list", "⬅️ К истории")]],
                         phase="start" if first else "end")


async def _exit(update, context):
    data = context.user_data[c.UD_MEETING_HISTORY]
    if data["admin"]:
        from .admin_client_card_handlers import begin_for_client
        return await begin_for_client(update, context, data["client"], return_page=data["return_page"],
                                      return_query=data.get("return_query"), return_archived=data["return_archived"],
                                      return_schedule=data.get("return_schedule"))
    if data.get("statistics_return"):
        from .client_statistics_handlers import return_from_meetings
        return await return_from_meetings(update, context, data["statistics_return"])
    from .appointment_handlers import handle_check_sessions
    return await handle_check_sessions(update, context)


async def _begin(update, context, data):
    if not await _access(update, context, data):
        return None
    common_utils.clear_user_conversation_data(context)
    data.update(owner=update.effective_user.id, expires=time.monotonic() + TTL,
                offset=0, exceptions_only=False)
    context.user_data[c.UD_MEETING_HISTORY] = data
    if data["admin"]:
        context.user_data[c.UD_ADMIN_SECTION] = "clients"
    try:
        refreshed = await meeting_history.refresh(context.bot_data["db"], data["chat_id"], _now())
        data["skipped"] = refreshed.skipped
    except (DatabaseOperationError, SQLAlchemyError, CalendarServiceError):
        logger.warning("meeting_history_refresh_unavailable")
        data["sync_failed"] = True
    try:
        if not await _access(update, context, data):
            return None
        return await _list(update, context)
    except (DatabaseOperationError, SQLAlchemyError, AdminBookingRejected):
        return await _render(update, context, UNAVAILABLE, [[_back(data)]], phase="unavailable")


async def begin_client(update, context, *, selection=None, statistics_return=None):
    if not await _private(update):
        return None
    return await _begin(update, context, {"chat_id": update.effective_user.id, "admin": False,
        "selection": selection,
        "statistics_return": statistics_return.copy() if statistics_return is not None else None})


async def begin_admin(update, context, client, *, return_page=0, return_query=None, return_archived=False,
                       return_schedule=None):
    return await _begin(update, context, {"chat_id": client["chat_id"], "admin": True,
        "client": deepcopy(client), "return_page": return_page, "return_query": return_query,
        "return_archived": return_archived, "return_schedule": return_schedule})


async def handle_action(update, context):
    if not await _private(update):
        return None
    query = update.callback_query
    if not query or not query.message:
        return None
    parts = (query.data or "").split(":")
    data = context.user_data.get(c.UD_MEETING_HISTORY)
    if (len(parts) != 3 or not _valid(data, update.effective_user.id, parts[2])
            or parts[1] not in data.get("actions", ())):
        await common_utils.answer_callback_safely(query, "Экран устарел. Откройте историю встреч заново.", show_alert=True)
        return None
    try:
        if not await _access(update, context, data, returning=parts[1] == "exit"):
            return None
        data.pop("token")
        await common_utils.answer_callback_safely(query)
        action = parts[1]
        if action == "exit":
            return await _exit(update, context)
        if action in data.get("visible", {}):
            return await _detail(update, context, data["visible"][action])
        if action in ("older", "newer"):
            return await _list(update, context, offset=data["offset"] + (PAGE_SIZE if action == "older" else -PAGE_SIZE))
        if action == "periods":
            return await _periods(update, context)
        if action == "custom":
            return await _date_prompt(update, context, first=True)
        if action == "exceptions":
            data["exceptions_only"] = not data.get("exceptions_only", False)
            return await _list(update, context, offset=0)
        if action == "all":
            data["selection"] = None
            return await _list(update, context, offset=0)
        if action in ("m1", "m3", "m12"):
            end = _now().date()
            index = max(12, end.year * 12 + end.month - 1 - int(action[1:]))
            year, month = divmod(index, 12)
            start = date(year, month + 1, min(end.day, calendar.monthrange(year, month + 1)[1]))
            # A future cancellation remains in "all", but must not extend a
            # retrospective preset into the future merely to make it nonempty.
            data["selection"] = (min(end, max(data["first_date"], start)), end)
            return await _list(update, context, offset=0)
        return await _list(update, context)
    except AdminBookingRejected:
        context.user_data.pop(c.UD_MEETING_HISTORY, None)
        await common_utils.answer_callback_safely(query, "Данные клиента изменились. Откройте его карточку заново.", show_alert=True)
        return None
    except (DatabaseOperationError, SQLAlchemyError):
        logger.warning("meeting_history_read_unavailable")
        return await _render(update, context, UNAVAILABLE, [[_back(data)]], phase="unavailable")


async def receive_date(update, context):
    if not await _private(update) or not update.message:
        return None
    data = context.user_data.get(c.UD_MEETING_HISTORY)
    if not _valid(data, update.effective_user.id):
        await update.message.reply_text("Экран устарел. Откройте историю встреч заново.")
        return None
    try:
        exiting = (update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT, "/cancel")
                   and data["phase"] not in ("start", "end"))
        if not await _access(update, context, data, returning=exiting):
            return None
        if update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT, "/cancel"):
            return await _list(update, context) if data["phase"] in ("start", "end") else await _exit(update, context)
        if data["phase"] not in ("start", "end"):
            await update.message.reply_text("Выберите встречу или период кнопками под историей.")
            return State.MEETING_HISTORY
        day = client_statistics.parse_date(update.message.text)
        if not data["first_date"] <= day <= data["last_date"]:
            raise client_statistics.PeriodRejected("Выберите дату в пределах доступной истории: "
                f"{data['first_date']:%d.%m.%Y} — {data['last_date']:%d.%m.%Y}.")
        if data["phase"] == "start":
            data["draft_start"] = day
            return await _date_prompt(update, context, first=False)
        if day < data["draft_start"]:
            raise client_statistics.PeriodRejected("Дата окончания должна быть не раньше даты начала.")
        data["selection"] = (data["draft_start"], day)
        return await _list(update, context, offset=0)
    except client_statistics.PeriodRejected as error:
        await update.message.reply_text(str(error), parse_mode=None, protect_content=True)
        return State.MEETING_HISTORY
    except AdminBookingRejected:
        context.user_data.pop(c.UD_MEETING_HISTORY, None)
        await update.message.reply_text("Данные клиента изменились. Откройте его карточку заново.")
        return None
    except (DatabaseOperationError, SQLAlchemyError):
        return await _render(update, context, UNAVAILABLE, [[_back(data)]], phase="unavailable")


def entry_handlers():
    return [CallbackQueryHandler(handle_action, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.MEETING_HISTORY: [CommandHandler("cancel", receive_date),
            MessageHandler(filters.ALL & ~filters.COMMAND, receive_date)]}
