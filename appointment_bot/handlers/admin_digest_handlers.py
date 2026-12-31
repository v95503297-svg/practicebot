"""Private therapist digest preferences, with version-bound one-use controls."""

from ..config import SCHEDULE_LABEL
import hmac
import logging
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from ..google_calendar_client import CalendarServiceError
from ..repositories import DatabaseOperationError
from . import admin_clients_handlers as clients, admin_panel_handlers as panel, common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
CALLBACK_PATTERN = r"^admin_digest:"
KINDS = {
    "day": "📅 Обзор дня",
    "week_plan": "📆 План недели",
    "week_result": "📊 Итоги недели",
    "month_result": "🗓 Итоги месяца",
}
WEEKDAYS = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
_ERRORS = (DatabaseOperationError, SQLAlchemyError, CalendarServiceError)
_EXPLANATIONS = {
    "day": "Сессии на день отправки, включая записи через бота и Alter.",
    "week_plan": "План на понедельник–воскресенье: при отправке в понедельник — текущая неделя, "
                 "в остальные дни — следующая.",
    "week_result": "В понедельник — итоги завершившейся недели. В остальные дни — текущая "
                   "неделя на момент отправки: прошедшие и ещё предстоящие встречи показаны отдельно.",
    "month_result": "В последний день — итоги текущего месяца на момент отправки. "
                    "1-го числа — итоги полностью завершившегося месяца.",
}


def parse_time(raw):
    """Accept H:MM and HH:MM; 24:00 is not a time of day."""
    match = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", raw.strip())
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise ValueError("Invalid time")
    return int(match[1]) * 60 + int(match[2])


def _clock(minute):
    return f"{minute // 60:02}:{minute % 60:02}"


def _schedule(pref):
    if pref.kind == "day":
        day = "ежедневно"
    elif pref.kind in {"week_plan", "week_result"}:
        day = WEEKDAYS[pref.weekday].lower()
    else:
        day = "последний день месяца" if pref.month_day == 0 else "1-е число следующего месяца"
    return f"{day}, {_clock(pref.minute)}"


def _live(data, admin_id):
    return (isinstance(data, dict) and data.get("admin_id") == admin_id
            and data.get("expires", 0) > time.monotonic() and isinstance(data.get("token"), str))


async def _render(update, context, text, actions, *, stage, **values):
    """Every view owns a new capability; sibling/previous screens cannot mutate it."""
    token = secrets.token_hex(8)
    context.user_data[c.UD_ADMIN_DIGEST] = {
        "admin_id": update.effective_user.id, "expires": time.monotonic() + 600,
        "token": token, "stage": stage, "actions": {action: value for action, _, value in actions}, **values,
    }
    context.user_data[c.UD_ADMIN_SECTION] = "schedule"
    buttons = [InlineKeyboardButton(label, callback_data=f"admin_digest:{action}:{token}")
               for action, label, _ in actions]
    if stage == "weekday":
        days, back = buttons[:-1], buttons[-1]
        rows = [days[index:index + 2] for index in range(0, len(days), 2)] + [[back]]
    else:
        rows = [[button] for button in buttons]
    if stage == "overview":
        rows.append([InlineKeyboardButton("⬅️ К расписанию", callback_data="admin_panel:schedule")])
    markup = InlineKeyboardMarkup(rows)
    if update.callback_query:
        await clients._edit_list(update.callback_query, text, markup)
    else:
        await update.effective_message.reply_text(text, reply_markup=markup, parse_mode=None, protect_content=True)
    return State.ADMIN_DIGEST


async def show_settings(update, context):
    if update.edited_message is not None or not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    try:
        preferences = context.bot_data["therapist_digests"].list_preferences(update.effective_user.id)
    except (ValueError, *_ERRORS) as error:
        return await _failure(update, context, error)
    actions = [(f"view_{pref.kind}", f"{KINDS[pref.kind]} · {'вкл' if pref.enabled else 'выкл'}", pref.kind)
               for pref in preferences]
    details = "\n".join(f"{'🟢' if pref.enabled else '⚪️'} {KINDS[pref.kind]}: {_schedule(pref)}"
                        for pref in preferences)
    return await _render(update, context,
        f"{panel.DIGESTS}\n\nНастройки сохраняются сразу, только для вас. Время — {SCHEDULE_LABEL}. "
        "Предпросмотр не включает отправку.\n"
        "Уведомления о записях, отменах и переносах не меняются.\n\n"
        + details + "\n\nИзменения — со следующей отправки. Пропущенные обзоры не накапливаются.\n"
        "Итоги считаются по календарю и не подтверждают фактическое посещение.", actions, stage="overview")


async def _detail(update, context, kind, *, notice=""):
    pref = context.bot_data["therapist_digests"].get_preference(update.effective_user.id, kind)
    text = (f"{KINDS[kind]}\n\n{'🟢 Включено' if pref.enabled else '⚪️ Выключено'}\n"
            f"Отправка: {_schedule(pref)} ({SCHEDULE_LABEL}).\n\n{_EXPLANATIONS[kind]}\n\n"
            "Настройки сохраняются сразу. Изменение времени само по себе не включает уведомление.")
    if notice:
        text += "\n\n" + notice
    actions = [("toggle", "🔕 Выключить" if pref.enabled else "🔔 Включить", not pref.enabled),
               ("time", f"🕒 Время: {_clock(pref.minute)}", None)]
    if kind in {"week_plan", "week_result"}:
        actions.append(("weekday", f"📅 День: {WEEKDAYS[pref.weekday]}", None))
    elif kind == "month_result":
        actions.append(("monthday", "📅 Когда подводить итоги", None))
    actions.extend([("preview", "👁 Предпросмотр следующего обзора", None), ("overview", "⬅️ К уведомлениям", None)])
    return await _render(update, context, text, actions, stage="detail", preference=pref)


async def _ask_time(update, context, pref, *, notice=""):
    presets = (8 * 60, 9 * 60, 18 * 60, 21 * 60)
    return await _render(update, context,
        f"{KINDS[pref.kind]} · время\n\nСейчас: {_clock(pref.minute)} ({SCHEDULE_LABEL}).\n"
        "Отправьте время, например 9:00 или 21:30, либо выберите кнопку.\n"
        "Время изменится сразу; включение или выключение обзора останется прежним."
        + ("\n\n" + notice if notice else ""),
        [(f"minute_{value}", _clock(value), value) for value in presets]
        + [("detail", "⬅️ Не менять время", None)], stage="time", preference=pref)


async def _ask_weekday(update, context, pref):
    return await _render(update, context,
        f"{KINDS[pref.kind]} · день отправки\n\n{_EXPLANATIONS[pref.kind]}\n"
        f"Время останется {_clock(pref.minute)} ({SCHEDULE_LABEL}).",
        [(f"weekday_{index}", label, index) for index, label in enumerate(WEEKDAYS)]
        + [("detail", "⬅️ Не менять день", None)], stage="weekday", preference=pref)


async def _ask_monthday(update, context, pref):
    return await _render(update, context,
        "🗓 Когда присылать итоги месяца?\n\n"
        "Последний день — текущий месяц на момент отправки; более поздние сессии ещё предстоящие.\n"
        "1-е число — весь предыдущий месяц завершён.\n"
        f"Время останется {_clock(pref.minute)} ({SCHEDULE_LABEL}).",
        [("monthday_0", "В последний день месяца", 0), ("monthday_1", "1-го числа следующего месяца", 1),
         ("detail", "⬅️ Не менять день", None)], stage="monthday", preference=pref)


async def _save(update, context, pref, **change):
    values = {field: getattr(pref, field) for field in ("enabled", "minute", "weekday", "month_day")}
    values.update(change)
    context.bot_data["therapist_digests"].update_preference(
        update.effective_user.id, pref.kind, **values, expected_version=pref.version,
    )
    return await _detail(update, context, pref.kind, notice="✅ Настройки сохранены.")


async def _preview_page(update, context, pref, pages, page=0):
    actions = []
    if page:
        actions.append(("prev", "⬅️ Предыдущая страница", page - 1))
    if page + 1 < len(pages):
        actions.append(("next", "Следующая страница ➡️", page + 1))
    actions.append(("detail", "⬅️ К настройке обзора", None))
    return await _render(update, context, pages[page], actions, stage="preview", preference=pref, pages=pages)


async def _failure(update, context, error):
    logger.warning("admin_digest_dialog_interrupted error_type=%s", type(error).__name__)
    text = ("Настройки изменились или больше недоступны. Откройте их заново."
            if isinstance(error, ValueError) else "Не удалось получить или сохранить данные. Попробуйте позже.")
    return await _render(update, context, text, [("overview", "⬅️ К уведомлениям", None)], stage="error")


async def handle_digest(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    data = context.user_data.get(c.UD_ADMIN_DIGEST)
    parts = (query.data or "").split(":")
    if (not query.message or len(parts) != 3 or not _live(data, update.effective_user.id)
            or not re.fullmatch(r"[0-9a-f]{16}", parts[2])
            or not hmac.compare_digest(parts[2], data["token"])
            or parts[1] not in data.get("actions", {})):
        await query.answer("Кнопка устарела. Откройте «Обзоры и итоги» заново.", show_alert=True)
        return None
    action, value = parts[1], data["actions"][parts[1]]
    data.pop("token")  # Invalidate before Telegram / Calendar awaits or a persistent update.
    await common_utils.answer_callback_safely(query)
    if context.user_data.get(c.UD_ADMIN_DIGEST) is not data or not await panel.authorize(update):
        return None
    try:
        if action == "overview":
            return await show_settings(update, context)
        if action.startswith("view_"):
            return await _detail(update, context, value)
        pref = data["preference"]
        if action == "detail":
            return await _detail(update, context, pref.kind)
        if action == "toggle":
            return await _save(update, context, pref, enabled=value)
        if action == "time":
            return await _ask_time(update, context, pref)
        if action.startswith("minute_"):
            return await _save(update, context, pref, minute=value)
        if action == "weekday":
            return await _ask_weekday(update, context, pref)
        if action.startswith("weekday_"):
            return await _save(update, context, pref, weekday=value)
        if action == "monthday":
            return await _ask_monthday(update, context, pref)
        if action.startswith("monthday_"):
            return await _save(update, context, pref, month_day=value)
        if action == "preview":
            pages = await context.bot_data["therapist_digests"].preview(update.effective_user.id, pref.kind)
            if context.user_data.get(c.UD_ADMIN_DIGEST) is not data or not await panel.authorize(update):
                return None  # A slow calendar read must not resurrect an abandoned dialog.
            return await _preview_page(update, context, pref, pages or ["На выбранный период встреч нет."])
        if action in {"next", "prev"}:
            return await _preview_page(update, context, pref, data["pages"], value)
    except (ValueError, *_ERRORS) as error:
        if context.user_data.get(c.UD_ADMIN_DIGEST) is not data or not await panel.authorize(update):
            return None
        return await _failure(update, context, error)
    return None


async def receive_time(update, context):
    if update.message is None or not await panel.authorize(update):
        return None
    data = context.user_data.get(c.UD_ADMIN_DIGEST)
    if not _live(data, update.effective_user.id):
        return await show_settings(update, context)
    if data.get("stage") != "time":
        await update.message.reply_text("Чтобы изменить время, нажмите «Время» в настройке нужного обзора.")
        return State.ADMIN_DIGEST
    try:
        minute = parse_time(update.message.text or "")
    except (ValueError, AttributeError):
        return await _ask_time(update, context, data["preference"],
                               notice="Введите время от 0:00 до 23:59, например 9:00 или 21:30.")
    data.pop("token")
    try:
        return await _save(update, context, data["preference"], minute=minute)
    except (ValueError, *_ERRORS) as error:
        return await _failure(update, context, error)


def entry_handlers():
    return [CallbackQueryHandler(handle_digest, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.ADMIN_DIGEST: [CommandHandler("cancel", panel.return_to_section),
        MessageHandler(filters.ALL & ~filters.COMMAND, receive_time)]}
