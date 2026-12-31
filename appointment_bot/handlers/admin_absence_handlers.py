"""Private administrative absence planning; never cancel existing meetings."""

from ..config import SCHEDULE_LABEL
import datetime as dt
import hmac
import logging
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from ..calendar_event_types import appointment_source, event_interval
from ..config import DEFAULT_TIMEZONE
from ..google_calendar_client import CalendarServiceError
from ..google_calendar_gateway import list_events
from ..therapist_absences import TherapistAbsenceRejected
from . import admin_clients_handlers as clients, admin_panel_handlers as panel, common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
CALLBACK_PATTERN = r"^admin_absence:"
PAGE_SIZE = 6


def _today():
    return dt.datetime.now(DEFAULT_TIMEZONE).date()


def parse_date(raw):
    raw = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        result = dt.date.fromisoformat(raw)
    else:
        if len(raw.split(".")) == 2:
            raw += f".{_today().year}"
        result = dt.datetime.strptime(raw, "%d.%m.%Y").date()
    if result >= dt.date.max - dt.timedelta(days=7):
        raise ValueError("Date outside safe planning range")
    return result


def _period(item):
    first = dt.date.fromisoformat(item["from_on"]).strftime("%d.%m.%Y")
    last = dt.date.fromisoformat(item["through_on"]).strftime("%d.%m.%Y")
    return first if first == last else f"{first} — {last}"


async def affected_appointments(first, last):
    """One bounded snapshot for review, no ownership inference or private fields."""
    start = DEFAULT_TIMEZONE.localize(dt.datetime.combine(dt.date.fromisoformat(first), dt.time.min))
    end = DEFAULT_TIMEZONE.localize(dt.datetime.combine(
        dt.date.fromisoformat(last) + dt.timedelta(days=1), dt.time.min,
    ))
    events = await list_events({
        "timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": True,
        "orderBy": "startTime", "fields": "nextPageToken,items(id,summary,status,start,end)",
    }, operation="просмотр встреч на время отсутствия терапевта")
    found, seen = [], set()
    for event in events:
        if not isinstance(event, dict) or event.get("status") == "cancelled":
            continue
        source = appointment_source(event.get("summary"))
        interval = event_interval(event.get("start"), event.get("end"))
        if (not source or not interval or interval[0] >= end or interval[1] <= start
                or not event.get("id") or event["id"] in seen):
            continue
        seen.add(event["id"])
        found.append({"start": interval[0], "end": interval[1], "source": source,
                      "name": clients._short_field(event.get("summary"), 100, "Встреча")})
    return sorted(found, key=lambda item: item["start"])


async def _render(update, context, text, actions, *, stage, **values):
    token = secrets.token_hex(8)
    context.user_data[c.UD_ADMIN_ABSENCE] = {
        "token": token, "expires": time.monotonic() + 600, "stage": stage,
        "actions": {action: value for action, _, value in actions}, **values,
    }
    context.user_data[c.UD_ADMIN_SECTION] = "schedule"
    rows = [[InlineKeyboardButton(label, callback_data=f"admin_absence:{action}:{token}")]
            for action, label, _ in actions]
    if stage == "list":
        rows.append([InlineKeyboardButton("⬅️ К расписанию", callback_data="admin_panel:schedule")])
    markup = InlineKeyboardMarkup(rows)
    if update.callback_query:
        await clients._edit_list(update.callback_query, text, markup)
    else:
        await update.effective_message.reply_text(text, reply_markup=markup, parse_mode=None, protect_content=True)
    return State.ADMIN_ABSENCE


async def show_absences(update, context, *, page=0, notice=""):
    if not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    try:
        records = context.bot_data["absence_service"].list_absences(update.effective_user.id)
    except (TherapistAbsenceRejected, SQLAlchemyError) as error:
        return await _failure(update, context, error)
    pages = max(1, (len(records) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), pages - 1)
    text = ("🏖 Отпуск и выходные\n\nНовые записи и автоматические продления на эти даты закрыты. "
            "Уже назначенные встречи сохраняются: перенос или отмену нужно согласовать отдельно.\n"
            f"Даты включительно, время · {SCHEDULE_LABEL}.")
    if notice:
        text += "\n\n" + notice
    if not records:
        text += "\n\nЗакрытых периодов пока нет."
    actions = [("new", "➕ Закрыть даты для записи", None)]
    for index, item in enumerate(records[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]):
        actions.append((f"view_{index}", "📅 " + _period(item), item))
    if pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
    for target, label in ((page - 1, "⬅️ Ранее"), (page + 1, "Позже ➡️")):
        if 0 <= target < pages:
            actions.append((f"page_{target}", label, target))
    return await _render(update, context, text, actions, stage="list")


async def _ask_first(update, context):
    return await _render(update, context,
        "🏖 С какой даты вы не работаете?\n\nВведите ДД.ММ.ГГГГ (например, 20.09.2026) "
        "или ДД.ММ для текущего года. Ничего ещё не меняется.",
        [("first_today", "С сегодняшнего дня", _today().isoformat()),
         ("first_tomorrow", "С завтрашнего дня", (_today() + dt.timedelta(days=1)).isoformat()),
         ("list", "Не менять расписание", None)], stage="first")


async def _ask_last(update, context, first):
    if dt.date.fromisoformat(first) < _today():
        raise TherapistAbsenceRejected("Выберите сегодняшнюю или будущую дату.")
    return await _render(update, context,
        f"🏖 Начало: {dt.date.fromisoformat(first):%d.%m.%Y}\n\n"
        "По какую дату включительно закрыть запись?\nВведите ДД.ММ.ГГГГ или выберите вариант.",
        [("last_day", "Только этот день", first),
         ("last_week", "7 дней", (dt.date.fromisoformat(first) + dt.timedelta(days=6)).isoformat()),
         ("new", "⬅️ Изменить начало", None), ("list", "Не менять расписание", None)],
        stage="last", first=first)


async def _preview(update, context, first, last):
    preview = context.bot_data["absence_service"].preview(update.effective_user.id, first, last)
    events = await affected_appointments(first, last)
    return await _review(update, context, preview, events, confirmed=False)


async def _review(update, context, preview, events, *, confirmed, page=0):
    pages = max(1, (len(events) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    text = (f"🏖 {_period(preview)}\n\n" +
            ("Период закрыт для новых записей." if confirmed else "Закрыть этот период для новых записей?") +
            "\nУже созданные встречи НЕ отменяются. Регулярное расписание клиентов сохраняется.\n\n" +
            f"Назначено встреч: {len(events)}. " +
            ("Согласуйте перенос или отмену с клиентами." if events else "На момент проверки встреч не найдено."))
    for item in events[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        text += (f"\n• {item['start']:%d.%m %H:%M}–{item['end']:%H:%M} · "
                 f"{'Alter' if item['source'] == 'alter' else 'бот'}\n  {item['name']}")
    text += "\n\nВстречи Alter изменяются на стороне Alter. Закрытие в боте не блокирует запись через Alter."
    if pages > 1:
        text += f"\nСтраница {page + 1} из {pages}"
    actions = []
    if confirmed:
        actions.extend([("refresh", "🔄 Проверить встречи", preview),
                        ("remove", "Открыть эти даты для записи", preview["id"])])
    else:
        actions.append(("save", "✅ Закрыть даты для записи", preview))
    for target, label in ((page - 1, "⬅️ Предыдущие встречи"), (page + 1, "Следующие встречи ➡️")):
        if 0 <= target < pages:
            actions.append((f"meetings_{target}", label, target))
    actions.append(("list", "⬅️ К периодам", None))
    return await _render(update, context, text, actions, stage="review", preview=preview,
                         events=events, confirmed=confirmed)


async def handle_absence(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    data = context.user_data.get(c.UD_ADMIN_ABSENCE)
    parts = (query.data or "").split(":")
    if (not query.message or len(parts) != 3 or not isinstance(data, dict)
            or not re.fullmatch(r"[0-9a-f]{16}", parts[2])
            or not isinstance(data.get("token"), str)
            or not hmac.compare_digest(parts[2], data["token"])
            or data.get("expires", 0) <= time.monotonic() or parts[1] not in data.get("actions", {})):
        await query.answer("Кнопка устарела. Откройте «Отпуск и выходные» заново.", show_alert=True)
        return None
    action, value = parts[1], data["actions"][parts[1]]
    data.pop("token")  # Consume before any awaited operation.
    await common_utils.answer_callback_safely(query)
    service, actor = context.bot_data["absence_service"], update.effective_user.id
    try:
        if action == "new":
            return await _ask_first(update, context)
        if action.startswith("first_"):
            return await _ask_last(update, context, value)
        if action.startswith("last_"):
            return await _preview(update, context, data["first"], value)
        if action.startswith("view_") or action == "refresh":
            current = service.preview_remove(actor, value["id"])["absence"]
            events = await affected_appointments(current["from_on"], current["through_on"])
            return await _review(update, context, current, events, confirmed=True)
        if action.startswith("meetings_"):
            return await _review(update, context, data["preview"], data["events"],
                                 confirmed=data["confirmed"], page=value)
        if action == "save":
            await service.save(actor, value)
            return await show_absences(update, context, notice="✅ Даты закрыты. Назначенные встречи не отменялись.")
        if action == "remove":
            removal = service.preview_remove(actor, value)
            return await _render(update, context, f"Открыть для новых записей: {_period(removal['absence'])}?\n\n"
                "Другие закрытые периоды сохранятся. Опубликованные свободные слоты снова смогут быть предложены клиентам.",
                [("confirm_remove", "✅ Открыть даты", removal),
                 ("refresh", "⬅️ К периоду", removal["absence"])], stage="remove")
        if action == "confirm_remove":
            await service.remove(actor, value)
            return await show_absences(update, context, notice="✅ Период открыт для записи.")
        return await show_absences(update, context, page=value if action.startswith("page_") else 0)
    except (TherapistAbsenceRejected, CalendarServiceError, SQLAlchemyError) as error:
        return await _failure(update, context, error)


async def _failure(update, context, error):
    text = str(error) if isinstance(error, TherapistAbsenceRejected) else "Не удалось проверить данные. Попробуйте позже."
    logger.warning("absence_dialog_interrupted error_type=%s", type(error).__name__)
    return await _render(update, context, text, [("list", "⬅️ К периодам", None)], stage="error")


async def receive_date(update, context):
    if not await panel.authorize(update):
        return None
    data = context.user_data.get(c.UD_ADMIN_ABSENCE, {})
    if data.get("stage") not in {"first", "last"} or data.get("expires", 0) <= time.monotonic():
        return await show_absences(update, context)
    try:
        selected = parse_date(update.message.text or "").isoformat()
    except (ValueError, AttributeError):
        await update.effective_message.reply_text("Введите существующую дату: ДД.ММ.ГГГГ, например 20.09.2026.")
        return State.ADMIN_ABSENCE
    try:
        if data["stage"] == "first":
            return await _ask_last(update, context, selected)
        return await _preview(update, context, data["first"], selected)
    except (TherapistAbsenceRejected, CalendarServiceError, SQLAlchemyError) as error:
        return await _failure(update, context, error)


def entry_handlers():
    return [CallbackQueryHandler(handle_absence, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.ADMIN_ABSENCE: [CommandHandler("cancel", panel.return_to_section),
                                 MessageHandler(filters.ALL & ~filters.COMMAND, receive_date)]}
