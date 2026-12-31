"""Opt-in waitlist preferences; drafts never change an active subscription."""

import datetime as dt
import hmac
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import texts
from ..booking_presentation import booking_timezone_label
from ..config import DEFAULT_TIMEZONE
from ..database_models import Client
from ..waitlist_time import parse_time_window
from . import common_utils, constants as c
from .states import State

DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
DAY_PRESETS = {
    "weekdays": ("Будни", (0, 1, 2, 3, 4)),
    "weekend": ("Выходные", (5, 6)),
    "everyday": ("Все дни", tuple(range(7))),
}
TIME_PRESETS = {
    "any": ("Любое время · 00:00–24:00", 0, 1440),
    "morning": ("Утром · 09:00–12:00", 540, 720),
    "afternoon": ("Днём · 12:00–17:00", 720, 1020),
    "evening": ("Вечером · 17:00–21:00", 1020, 1260),
}
EXPIRED = "Кнопка устарела. Откройте /waitlist заново. Действующие настройки не изменены."
EXPLANATION = (
    "Сообщу о свободном времени — уведомление не бронирует встречу. Запишитесь сами. "
    "Не чаще раза в час."
)


def entry_handlers():
    return [CommandHandler("waitlist", open_waitlist),
            MessageHandler(filters.Text([texts.WAITLIST_TEXT]), open_waitlist),
            CallbackQueryHandler(handle_callback, pattern=r"^waitlist:")]


def state_handlers():
    return {State.WAITLIST_CONFIG: [CommandHandler("cancel", cancel_setup),
                                  MessageHandler(filters.TEXT & ~filters.COMMAND, receive_time)]}


async def _ready(update, context):
    user, chat = update.effective_user, update.effective_chat
    message = None
    if not user or not chat or chat.type != "private" or chat.id != user.id:
        message = "Лист ожидания доступен только в личном чате с ботом: /waitlist."
    elif context.bot_data.get("waitlist") is None:
        message = "Лист ожидания временно недоступен. Попробуйте позже."
    else:
        try:
            with context.bot_data["db"].get_session() as session:
                client = session.get(Client, user.id)
                if client is None:
                    context.user_data.pop(c.UD_WAITLIST_DRAFT, None)
                    message = "Профиль не найден. Нажмите /start, чтобы представиться боту."
                else:
                    context.user_data[c.UD_NAME] = client.name
                    context.user_data[c.UD_TELEGRAM_CONTACT] = client.telegram_contact
        except SQLAlchemyError:
            message = "Не удалось проверить профиль. Попробуйте позже."
    if message:
        if update.callback_query:
            await update.callback_query.answer(message, show_alert=True)
        else:
            await update.effective_message.reply_text(message)
        return False
    return True


async def _display(update, text, rows):
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=Markup(rows))
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                raise
    else:
        await update.effective_message.reply_text(text, reply_markup=Markup(rows))


def _clock(minute):
    return f"{minute // 60:02}:{minute % 60:02}"


def _window(start, end):
    return f"{_clock(start)}–{_clock(end)}"


def _days_label(days):
    selected = tuple(sorted(days))
    if selected == tuple(range(7)):
        return "Каждый день"
    return ", ".join(DAYS[day] for day in selected) if selected else "Пока не выбраны"


def _time_label(start, end):
    window = _window(start, end)
    return f"Любое время ({window})" if (start, end) == (0, 1440) else window


async def _status(update, context, note=""):
    current = context.bot_data["waitlist"].get(update.effective_user.id)
    text = f"{texts.WAITLIST_TEXT}\n\n" + (note + "\n\n" if note else "")
    rows = [[Button("✏️ Изменить" if current else "Настроить уведомления", callback_data="waitlist:edit")]]
    if current:
        expiry = dt.datetime.fromtimestamp(current["expires_at"], DEFAULT_TIMEZONE)
        text += (f"✅ Уведомления включены\nДни: {_days_label(current['weekdays'])}\n"
                 f"Время: {_time_label(current['start_minute'], current['end_minute'])}\n"
                 f"До: {expiry:%d.%m.%Y %H:%M}\n\n")
        rows.append([Button("Выключить уведомления", callback_data=f"waitlist:off:{current['generation']}")])
    else:
        text += "Сейчас уведомления о свободном времени выключены.\n\n"
    rows.append([Button("🏠 Главное меню", callback_data="waitlist:close")])
    await common_utils.replace_reply_keyboard(update, texts.WAITLIST_TEXT, main_menu=True)
    await _display(update, text + booking_timezone_label() + "\n\n" + EXPLANATION, rows)
    return State.CHOOSING


async def open_waitlist(update, context):
    if not await _ready(update, context):
        return None
    if update.callback_query:
        await common_utils.answer_callback_safely(update.callback_query)
    common_utils.clear_user_conversation_data(context)
    return await _status(update, context)


def _draft(update, context):
    draft = context.user_data.get(c.UD_WAITLIST_DRAFT)
    return draft if (isinstance(draft, dict) and draft.get("owner") == update.effective_user.id
                     and draft.get("expires", 0) > time.monotonic()) else None


async def _render_draft(update, draft, note=""):
    token = secrets.token_hex(4)
    draft["token"] = token
    button = lambda label, action: Button(label, callback_data=f"waitlist:{action}:{token}")
    rows = []
    days = _days_label(draft["weekdays"])
    if draft["phase"] == "days":
        text = (f"{texts.WAITLIST_TEXT} · Шаг 1 из 3\n\n"
                f"В какие дни вам удобно? Можно выбрать несколько.\nВыбрано: {days}")
        rows = [[button(label, f"days_{key}") for key, (label, _) in DAY_PRESETS.items()]]
        rows += [[button(("✅ " if day in draft["weekdays"] else "") + DAYS[day], f"day_{day}")
                 for day in range(start, min(start + 4, 7))] for start in (0, 4)]
        rows.append([button("Далее: время", "next")])
    elif draft["phase"] == "time":
        text = f"{texts.WAITLIST_TEXT} · Шаг 2 из 3\n\nДни: {days}\n"
        if "start" in draft and "end" in draft:
            window = _window(draft["start"], draft["end"])
            text += f"Выбранное время: {_time_label(draft['start'], draft['end'])}\n"
            rows.append([button(f"Оставить {window}", "keep_time")])
        if draft.get("manual"):
            text += "\nНапишите удобный диапазон, например 9–18, 9:30–18:00 или с 9 до 18.\n"
            rows.append([button("⬅️ Варианты времени", "presets")])
        else:
            text += "\nВ какое время вам удобно? Выберите вариант или напишите свой диапазон, например 9–18.\n"
            rows += [[button(label, f"slot_{key}")] for key, (label, _, _) in TIME_PRESETS.items()]
            rows.append([button("✏️ Свой диапазон", "custom")])
        text += "Встреча должна целиком помещаться в выбранные часы.\n" + booking_timezone_label()
        rows.append([button("⬅️ Выбрать дни", "days")])
    else:
        text = (f"{texts.WAITLIST_TEXT} · Шаг 3 из 3\n\nПроверьте настройки\n"
                f"Дни: {days}\nВремя: {_time_label(draft['start'], draft['end'])}\n"
                + booking_timezone_label() + "\n\n" + EXPLANATION
                + f"\nВстреча должна закончиться не позднее {_clock(draft['end'])}."
                + "\n\nПосле подтверждения — уведомления на 30 дней.")
        label = "✅ Сохранить на 30 дней" if draft.get("editing") else "✅ Включить на 30 дней"
        rows += [[button(label, "confirm")], [button("Изменить дни", "days"), button("Изменить время", "time")]]
    rows.append([button("Отменить настройку", "discard")])
    if note:
        text += "\n\n" + note
    await _display(update, text, rows)
    return State.WAITLIST_CONFIG


async def _discard_setup(update, context):
    common_utils.clear_user_conversation_data(context)
    return await _status(update, context, "Настройка отменена.")


async def cancel_setup(update, context):
    if not await _ready(update, context):
        return None
    return await _discard_setup(update, context)


async def handle_callback(update, context):
    if not await _ready(update, context):
        return None
    query = update.callback_query
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""
    if len(parts) == 2 and action in {"open", "edit", "close", "book"}:
        await common_utils.answer_callback_safely(query)
        common_utils.clear_user_conversation_data(context)
        if action == "close":
            return await common_utils.show_main_menu(update, context)
        if action == "book":
            from .booking_handlers import initiate_date_selection_for_booking
            return await initiate_date_selection_for_booking(update, context)
        if action == "open":
            return await _status(update, context)
        current = context.bot_data["waitlist"].get(update.effective_user.id)
        draft = {"owner": update.effective_user.id, "expires": time.monotonic() + 600,
                 "phase": "days", "weekdays": list(current["weekdays"]) if current else [],
                 "editing": current is not None}
        if current:
            draft.update(start=current["start_minute"], end=current["end_minute"])
        context.user_data[c.UD_WAITLIST_DRAFT] = draft
        await common_utils.replace_reply_keyboard(update, texts.WAITLIST_TEXT)
        return await _render_draft(update, draft)
    if len(parts) == 3 and action == "off" and re.fullmatch(r"[0-9a-f]{32}", parts[2]):
        await common_utils.answer_callback_safely(query)
        common_utils.clear_user_conversation_data(context)
        changed = context.bot_data["waitlist"].disable(update.effective_user.id, generation=parts[2])
        return await _status(update, context, "Уведомления выключены." if changed else EXPIRED)
    draft = _draft(update, context)
    if (len(parts) != 3 or not draft or not isinstance(draft.get("token"), str)
            or not hmac.compare_digest(parts[2], draft["token"])):
        await query.answer(EXPIRED, show_alert=True)
        return None
    draft.pop("token")  # Consume before the first await and before subscribe.
    await common_utils.answer_callback_safely(query)
    if action == "discard":
        return await _discard_setup(update, context)
    if re.fullmatch(r"day_[0-6]", action) and draft["phase"] == "days":
        day = int(action[-1])
        if day in draft["weekdays"]:
            draft["weekdays"].remove(day)
        else:
            draft["weekdays"].append(day)
    elif action.startswith("days_") and action[5:] in DAY_PRESETS and draft["phase"] == "days":
        draft["weekdays"] = list(DAY_PRESETS[action[5:]][1])
    elif action == "next" and draft["phase"] == "days":
        if draft["weekdays"]:
            draft.update(phase="time", manual=False)
        else:
            return await _render_draft(update, draft, "Выберите хотя бы один день.")
    elif action == "days" and draft["phase"] in ("time", "confirm"):
        draft["phase"] = "days"
    elif action == "time" and draft["phase"] == "confirm":
        draft.update(phase="time", manual=False)
    elif action in ("custom", "presets") and draft["phase"] == "time":
        draft["manual"] = action == "custom"
    elif action.startswith("slot_") and action[5:] in TIME_PRESETS and draft["phase"] == "time":
        _, first, last = TIME_PRESETS[action[5:]]
        draft.update(phase="confirm", start=first, end=last)
    elif action == "keep_time" and draft["phase"] == "time" and "start" in draft and "end" in draft:
        draft["phase"] = "confirm"
    elif action == "confirm" and draft["phase"] == "confirm":
        try:
            context.bot_data["waitlist"].subscribe(update.effective_user.id, sorted(draft["weekdays"]),
                                                  draft["start"], draft["end"])
        except (SQLAlchemyError, ValueError):
            common_utils.clear_user_conversation_data(context)
            return await _status(update, context, "Не удалось сохранить настройки. Проверьте их и попробуйте снова.")
        common_utils.clear_user_conversation_data(context)
        return await _status(update, context, "Настройки сохранены на 30 дней.")
    return await _render_draft(update, draft)


async def receive_time(update, context):
    if not await _ready(update, context):
        return None
    if update.message.text == texts.CANCEL_ACTION_TEXT:
        return await _discard_setup(update, context)
    draft = _draft(update, context)
    if not draft:
        common_utils.clear_user_conversation_data(context)
        return await _status(update, context, EXPIRED)
    if update.message.text == texts.BACK_BUTTON_TEXT:
        if draft["phase"] == "days":
            return await _discard_setup(update, context)
        if draft["phase"] == "confirm":
            draft.update(phase="time", manual=False)
        elif draft.get("manual"):
            draft["manual"] = False
        else:
            draft["phase"] = "days"
        return await _render_draft(update, draft)
    if draft["phase"] != "time":
        return await _render_draft(update, draft, "Используйте кнопки текущего шага.")
    window = parse_time_window(update.message.text)
    if window is not None:
        draft.update(phase="confirm", start=window[0], end=window[1])
        return await _render_draft(update, draft)
    return await _render_draft(update, draft,
                               "Не получилось прочитать диапазон. Например: 9–18 или 9:30–18:00. "
                               "Укажите время от 00:00 до 24:00; конец должен быть позже начала в тот же день.")
