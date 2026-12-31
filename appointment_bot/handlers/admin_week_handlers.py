"""Private administrator weekly overview and paginated daily timeline."""

import datetime as dt
import hmac
import logging
import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler

from .. import therapist_schedule as schedule
from ..booking_presentation import booking_timezone_label
from ..config import DEFAULT_TIMEZONE
from ..google_calendar_client import CalendarServiceError
from ..repositories import DatabaseOperationError
from ..statistics import format_duration
from . import admin_panel_handlers as panel, common_utils
from .constants import UD_ADMIN_SECTION
from .states import State

logger = logging.getLogger(__name__)
WEEK_TEXT = "📆 Неделя"
UD_ADMIN_WEEK = "admin_week_view"
CALLBACK_PATTERN = r"^admin_week:"
VIEW_TTL_SECONDS = 600
DAY_PAGE_SIZE = 8
DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def _now():
    return dt.datetime.now(DEFAULT_TIMEZONE)


def _short(text, maximum):
    return text if len(text) <= maximum else text[:maximum - 1] + "…"


def _range(first, last, day):
    return f"{first:%H:%M}–" + ("24:00" if last.date() > day else last.strftime("%H:%M"))


def _appointment_line(item, day, *, maximum=48):
    # The schedule service already normalized both endpoints into the schedule zone.
    continued = item.start.date() < day
    start = schedule.midnight(day) if continued else item.start
    label = _range(start, item.end, day)
    name = _short(item.name, maximum)
    return f"{label} · {name}" + (" [Alter]" if item.source == "alter" else "") + (
        " (продолжение)" if continued else ""
    ) + (" · Пропуск" if item.no_show else "")


def _duration(seconds):
    """На узком экране убираем только нулевые часы или минуты."""
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} мин"
    if minutes % 60 == 0:
        return f"{minutes // 60} ч"
    return format_duration(seconds)


def _daily_totals(day):
    count = f"Встреч: {day.starts}"
    if day.continuations:
        count += f" · Продолжаются: {day.continuations}"
    return count + f" · Занято: {_duration(day.busy_seconds)}" + (
        " · ⚠️ Пересечение" if day.overlapping else ""
    )


def overview_text(week):
    lines = [f"📆 {week.start:%d.%m.%Y} — {(week.start + dt.timedelta(days=6)):%d.%m.%Y}",
             booking_timezone_label(),
             f"Встреч: {week.count} · Бот: {week.bot_count} · Alter: {week.alter_count}",
             f"Занято за неделю: {_duration(week.busy_seconds)}",
             f"Промежутки: {_duration(week.gap_seconds)}"]
    today = _now().date()
    empty = []
    for day in week.days:
        title = f"{DAYS[day.date.weekday()]} {day.date:%d.%m}"
        if day.date == today:
            title += " (сегодня)"
        if not day.appointments:
            empty.append(title)
            continue
        lines.extend(["", f"{title} · {_daily_totals(day)}"])
        lines.extend(_appointment_line(item, day.date) for item in day.appointments[:2])
        if len(day.appointments) > 2:
            lines.append(f"… ещё {len(day.appointments) - 2} · Откройте день ниже.")
    if len(empty) == len(week.days):
        lines.extend(["", "Нет клиентских встреч за неделю."])
    elif empty:
        lines.extend(["", "Без клиентских встреч", " · ".join(empty)])
    if week.skipped:
        lines.extend(["", f"⚠️ Не учтено записей с неполными данными: {week.skipped}."])
    if week.busy_seconds:
        notes = ["Личные события скрыты."]
        if week.gap_seconds:
            notes.append("Промежутки могут быть заняты.")
        if any(day.overlapping for day in week.days):
            notes.append("Пересечения учтены один раз.")
        if week.start <= today:
            notes.append("Запись не подтверждает посещение.")
        lines.extend(["", " ".join(notes)])
    return "\n".join(lines)


def _timeline(day):
    # Attach a gap to the following meeting so it never consumes a button slot
    # or leaves a page with just a gap. The calendar service orders the meetings.
    gaps = {end: f"⏱ {_range(start, end, day.date)} · {_duration((end - start).total_seconds())}"
            for start, end in day.gaps}
    return [(item.event_id, _appointment_line(item, day.date, maximum=60), gaps.pop(item.start, None))
            for item in day.appointments]


def day_text(day, page, *, timeline=None):
    timeline = _timeline(day) if timeline is None else timeline
    pages = max(1, (len(timeline) + DAY_PAGE_SIZE - 1) // DAY_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    title = f"📅 {DAYS[day.date.weekday()]} {day.date:%d.%m.%Y}"
    if day.date == _now().date():
        title += " · Сегодня"
    lines = [title, booking_timezone_label(), ""]
    if not timeline:
        lines.append("Нет клиентских встреч.")
    else:
        lines.append(_daily_totals(day))
        visible = timeline[page * DAY_PAGE_SIZE:(page + 1) * DAY_PAGE_SIZE]
        if day.gaps:
            lines.append(f"Промежутки за день: {_duration(day.gap_seconds)}")
            lines.extend(gap for _, _, gap in visible if gap)
        lines.extend(["", "Нажмите на встречу, чтобы открыть карточку. После встречи можно отметить пропуск."])
    if pages > 1:
        lines.extend(["", f"Страница {page + 1} из {pages}"])
    lines.extend(["", "Личные события скрыты." + (" Промежутки могут быть заняты." if day.gaps else "")])
    if day.skipped:
        lines.append(f"⚠️ Не учтено записей с неполными данными: {day.skipped}.")
    return "\n".join(lines), page, pages


async def _write(update, text, keyboard):
    query = update.callback_query
    options = dict(entities=common_utils.heading_entities(text), reply_markup=keyboard,
                   parse_mode=None, disable_web_page_preview=True)
    if query and getattr(query.message, "has_protected_content", False) is True:
        try:
            await query.edit_message_text(text, **options)
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                raise
        return query.message.message_id
    message = await update.effective_message.reply_text(
        text, protect_content=True, **options,
    )
    return message.message_id


async def _render(update, context, first, *, day=None, page=0, direct=False):
    # Remove the previous screen's authority before any asynchronous read.
    token = secrets.token_hex(8)
    actions, rows = {}, []
    data = {"token": token, "expires": time.monotonic() + VIEW_TTL_SECONDS,
            "week_start": first.isoformat(), "actions": actions, "day": day, "direct": direct,
            "admin_id": update.effective_user.id, "page": page}
    context.user_data[UD_ADMIN_WEEK] = data

    def button(action, text, value):
        actions[action] = value
        return InlineKeyboardButton(text, callback_data=f"admin_week:{action}:{token}")

    try:
        db = context.bot_data.get("db")
        options = {"db": db, "now": _now()} if db is not None else {}
        if day is not None:
            daily = await schedule.load_day(first + dt.timedelta(days=day), **options)
        else:
            week = await schedule.load_week(first, **options)
        if day is None:
            text = overview_text(week)
            days = [button(f"day_{index}", f"{DAYS[index]} {value.date:%d.%m}", (index, 0))
                    for index, value in enumerate(week.days) if value.appointments]
            rows.extend(days[index:index + 3] for index in range(0, len(days), 3))
        else:
            timeline = _timeline(daily)
            text, page, pages = day_text(daily, page, timeline=timeline)
            data["page"] = page
            for index, entry in enumerate(timeline[page * DAY_PAGE_SIZE:(page + 1) * DAY_PAGE_SIZE]):
                event_id, label, _ = entry
                rows.append([button(f"event_{index}", label, event_id)])
            navigation = []
            for target, label in ((page - 1, "⬅️ Раньше"), (page + 1, "Позже ➡️")):
                if 0 <= target < pages:
                    navigation.append(button(f"page_{target}", label, (day, target)))
            if navigation:
                rows.append(navigation)
            if direct:
                adjacent = []
                for action, step in (("day_prev", -1), ("day_next", 1)):
                    try:
                        target = daily.date + dt.timedelta(days=step)
                        schedule.monday_for(target)
                    except (ValueError, OverflowError):
                        continue
                    title = f"{DAYS[target.weekday()]} {target:%d.%m}"
                    label = f"‹ {title}" if step < 0 else f"{title} ›"
                    adjacent.append(button(action, label, target.isoformat()))
                if adjacent:
                    rows.append(adjacent)
    except (CalendarServiceError, DatabaseOperationError) as error:
        logger.warning("weekly_schedule_read_failed error_type=%s", type(error).__name__)
        text = "⚠️ Не удалось получить расписание и отметки. Это не означает, что записей нет. Попробуйте ещё раз."
        rows.append([button("retry", "🔄 Повторить", (day, page))])
    if not await panel.authorize(update) or context.user_data.get(UD_ADMIN_WEEK) is not data:
        return None
    if day is None:
        navigation = []
        for action, amount, label in (("previous", -7, "⬅️ Предыдущая"), ("next", 7, "Следующая ➡️")):
            try:
                target = schedule.monday_for(first + dt.timedelta(days=amount))
            except (ValueError, OverflowError):
                continue
            navigation.append(button(action, label, target.isoformat()))
        if navigation:
            rows.append(navigation)
        if first != schedule.monday_for(_now().date()):
            rows.append([button("current", "📍 Текущая неделя", None)])
        rows.append([button("back", "⬅️ К расписанию", None)])
    elif direct:
        rows.append([button("back", "⬅️ К расписанию", None)])
    else:
        rows.append([button("overview", "⬅️ К неделе", None)])
    context.user_data[UD_ADMIN_SECTION] = "schedule"
    try:
        data["message_id"] = await _write(update, text, InlineKeyboardMarkup(rows))
    except TelegramError:
        data.pop("token", None)
        logger.warning("weekly_schedule_display_failed")
    return State.ADMIN_PANEL


async def show_week(update, context, *, week_start=None):
    if not await panel.authorize(update):
        return None
    if update.effective_message is None:
        return None
    if update.callback_query:
        await common_utils.answer_callback_safely(update.callback_query)
    first = schedule.monday_for(week_start if week_start is not None else _now().date())
    common_utils.clear_user_conversation_data(context)
    return await _render(update, context, first)


async def show_day(update, context, day, *, page=0, direct=True):
    """Same cards from Today, Tomorrow, typed date, /view_day and weekly timeline."""
    if not await panel.authorize(update) or update.effective_message is None:
        return None
    first = schedule.monday_for(day)
    common_utils.clear_user_conversation_data(context)
    return await _render(update, context, first, day=day.weekday(), page=page, direct=direct)


async def week_callback(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    data = context.user_data.get(UD_ADMIN_WEEK)
    parts = (query.data or "").split(":") if query else []
    valid = (query is not None and query.message is not None and len(parts) == 3
             and parts[0] == "admin_week" and re.fullmatch(r"[0-9a-f]{16}", parts[2])
             and isinstance(data, dict) and isinstance(data.get("token"), str)
             and data.get("admin_id") == update.effective_user.id
             and hmac.compare_digest(data["token"], parts[2])
             and data.get("expires", 0) > time.monotonic()
             and query.message.message_id == data.get("message_id")
             and parts[1] in data.get("actions", {}))
    if not valid:
        if query:
            await query.answer("Этот экран устарел. Откройте «Неделя» в расписании заново.", show_alert=True)
        return None
    action, value = parts[1], data["actions"][parts[1]]
    first = schedule.monday_for(dt.date.fromisoformat(data["week_start"]))
    context.user_data.pop(UD_ADMIN_WEEK, None)
    await common_utils.answer_callback_safely(query)
    if action == "back":
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        return await panel.open_menu(update, context, "schedule")
    if action in ("previous", "next"):
        return await _render(update, context, dt.date.fromisoformat(value))
    if action in ("day_prev", "day_next"):
        target = dt.date.fromisoformat(value)
        return await _render(update, context, schedule.monday_for(target), day=target.weekday(), direct=True)
    if action == "current":
        return await _render(update, context, schedule.monday_for(_now().date()))
    if action == "overview":
        return await _render(update, context, first)
    if action.startswith("event_"):
        from .admin_attendance_handlers import begin_for_event
        return await begin_for_event(update, context, value,
            return_day=first + dt.timedelta(days=data["day"]), return_page=data["page"],
            direct=data["direct"], open_client=True)
    day, page = value
    return await _render(update, context, first, day=day, page=page, direct=data["direct"])


def build_handlers():
    return [CallbackQueryHandler(week_callback, pattern=CALLBACK_PATTERN)]
