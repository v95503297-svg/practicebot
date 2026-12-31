"""Token-bound, read-only preview followed by a recoverable single-session move."""

import asyncio
import datetime as dt
import hmac
import logging
import secrets
import time
from copy import deepcopy

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, TypeHandler

from .. import google_calendar_services as calendar
from .. import booking_policy, texts
from ..booking_presentation import booking_timezone_label, format_booking_date, slot_choice_hint, schedule_timezone_phrase
from ..client_admin import ClientDeletionBusyError
from ..client_timezones import format_booking_moment, format_slot_time, read_context_timezone
from ..config import DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD, settings
from ..database_models import PendingRecurringOperation, PendingReschedule
from ..repositories import DatabaseOperationError
from ..rescheduling import RescheduleRejected, future_owned, interval, suitable_slot
from ..reschedule_notifications import notify_reschedule
from . import common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
PREVIEW_TTL = 600


def build_pending_reschedule_guard(db):
    """Block competing actions while a durable Calendar operation is incomplete."""
    async def guard(update, context):
        if not update.effective_user:
            return
        # Read-only invitation access does not interfere with Calendar recovery.
        # Access/block and edited-update guards still run before this guard.
        query, incoming = update.callback_query, getattr(update, "effective_message", None)
        # A sole administrator must be able to reconcile their own test booking.
        # This is a narrow navigation/review exemption, not permission to book,
        # cancel, edit a rule, or bypass per-client backend locks.
        chat = getattr(update, "effective_chat", None)
        if (update.effective_user.id in settings.ADMIN_IDS and getattr(chat, "type", None) == "private"
                and getattr(chat, "id", None) == update.effective_user.id):
            words = (incoming.text or "").split(maxsplit=1) if incoming and not query else []
            command = words[0].split("@")[0] if words else ""
            parts = (getattr(query, "data", "") or "").split(":")
            if command == "/review" or (len(parts) == 3 and parts[0] == "admin_card"
                                         and parts[1] in {"review", "confirm_review", "card"}):
                return
        if ((query and getattr(query, "data", None) in
             {"session_link:open", "session_link:contact", "session_link:menu", "session_link:profile", "session_link:settings"})
                or (incoming and not query and incoming.text in
                    (texts.SESSION_LINK_TEXT, texts.PROFILE_MENU_TEXT, texts.PROFILE_SETTINGS_TEXT))):
            return
        try:
            with db.get_session() as session:
                chat_id = update.effective_user.id
                row = session.query(PendingReschedule.chat_id).filter_by(chat_id=chat_id).union(
                    session.query(PendingRecurringOperation.chat_id).filter_by(chat_id=chat_id)
                ).first()
            if row is None:
                return
            message = ("Предыдущее изменение записи ещё проверяется. Не нужно повторять запись или отмену. "
                       "Если проверка затянулась, свяжитесь с терапевтом.")
            if update.effective_user.id in settings.ADMIN_IDS:
                message += " Для проверки собственной записи используйте /review."
        except SQLAlchemyError:
            message = "Не удалось проверить состояние записи. Попробуйте позже."
            logger.error("Pending booking operation guard: database unavailable.")
        try:
            if update.callback_query:
                await update.callback_query.answer(message, show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Pending booking operation notice unavailable; action remains rejected.")
        raise ApplicationHandlerStop
    return TypeHandler(Update, guard)


def _appointment_label(event, client_timezone=None):
    start = interval(event)[0]
    day = start.date().isoformat()
    return f"{format_booking_date(day)} · {format_slot_time(day, start.strftime('%H:%M'), client_timezone)}"


def _appointment_moment(event, client_timezone=None):
    start = interval(event)[0]
    return format_booking_moment(start.date().isoformat(), start.strftime("%H:%M"), client_timezone)


def _stage_prompt(data, stage, options, client_timezone, fallback):
    if stage == "source":
        return ("↪️ Перенос встречи\n\nКакую запись перенести?\n"
                "Старая запись останется до успешного переноса.\n\n" + booking_timezone_label(client_timezone))
    if stage == "date":
        return (f"↪️ Перенос: {_appointment_label(data['source'], client_timezone)}\n\n"
                + (f"Выберите новую дату {schedule_timezone_phrase()}." if options else
                   "Подходящих свободных дат сейчас нет. Старая запись остаётся."))
    if stage == "time":
        slots = [slot for _, slot in options]
        return (f"📅 {format_booking_date(data['date'])} ({schedule_timezone_phrase()})\n"
                + booking_timezone_label(client_timezone) + "\n\n"
                + (slot_choice_hint(slots) if slots else
                   "На эту дату подходящего времени уже нет. Выберите другую дату."))
    if stage == "confirm":
        new = {"start": data["slot"]["start_obj"], "end": data["slot"]["end_obj"]}
        return (f"↪️ Подтвердите перенос\n\nБыло:\n{_appointment_moment(data['source'], client_timezone)}\n\n"
                f"Будет:\n{_appointment_moment(new, client_timezone)}\n\n"
                "Переносится только эта встреча. Регулярное расписание, если оно есть, не изменится.\n"
                "Старая запись будет освобождена только после закрепления нового времени.")
    return fallback


async def _render(update, context, stage, options, prompt="", *, page=0):
    data = context.user_data[c.UD_RESCHEDULE]
    try:
        client_timezone = read_context_timezone(context, update.effective_chat.id)
    except (SQLAlchemyError, DatabaseOperationError):
        return await common_utils.show_main_menu(
            update, context, "Не удалось прочитать настройки времени. Попробуйте позже. Запись не изменена.",
        )
    prompt = _stage_prompt(data, stage, options, client_timezone, prompt)
    token = secrets.token_hex(8)
    size = 8 if stage == "date" else 12 if stage == "time" else 5
    pages = max(1, (len(options) + size - 1) // size)
    page = min(max(0, page), pages - 1)
    data.update(stage=stage, options=options, prompt=prompt, page=page, token=token,
                expires=time.monotonic() + PREVIEW_TTL)
    actions = {}
    rows = []
    columns = 2 if stage == "date" else 3 if stage == "time" else 1
    if stage == "time" and client_timezone != DEFAULT_TIMEZONE.zone:
        columns = 1  # Dual-zone labels must remain legible on narrow phones.
    group = []
    for index in range(page * size, min(len(options), (page + 1) * size)):
        label, value = options[index]
        if stage == "source":
            label = _appointment_label(value, client_timezone)
        elif stage == "time":
            label = (('⭐ ' if value.get('recommended') else '')
                     + format_slot_time(data["date"], value["time_str"], client_timezone))
        action = f"pick_{index}"
        actions[action] = value
        # Do not put a recommended time and an ordinary time in the same row.
        if group and stage == "time" and group[0].text.startswith("⭐") != label.startswith("⭐"):
            rows.append(group)
            group = []
        group.append(InlineKeyboardButton(label, callback_data=f"move:{action}:{token}"))
        if len(group) == columns:
            rows.append(group)
            group = []
    if group:
        rows.append(group)
    nav = []
    for target, label in ((page - 1, "⬅️ Предыдущие"), (page + 1, "Следующие ➡️")):
        if 0 <= target < pages:
            action = f"page_{target}"
            actions[action] = target
            nav.append(InlineKeyboardButton(label, callback_data=f"move:{action}:{token}"))
    if nav:
        rows.append(nav)
    controls = []
    if stage == "confirm":
        controls.extend([("confirm", "✅ Подтвердить перенос"), ("times", "Изменить выбор")])
    if stage == "time":
        controls.append(("dates", "📅 Другая дата"))
    if stage not in ("source", "confirm"):
        controls.append(("sources", "⬅️ Выбрать другую встречу"))
    controls.append(("cancel", "Не менять запись"))
    for action, label in controls:
        actions[action] = None
        rows.append([InlineKeyboardButton(label, callback_data=f"move:{action}:{token}")])
    data["actions"] = actions
    if pages > 1:
        prompt += f"\n\nСтраница {page + 1} из {pages}"
    await update.callback_query.edit_message_text(prompt, reply_markup=InlineKeyboardMarkup(rows))
    return State.RESCHEDULING


async def begin_reschedule(update, context):
    common_utils.clear_user_conversation_data(context)
    try:
        events = await calendar.get_raw_user_appointments(update.effective_chat.id)
    except calendar.CalendarServiceError:
        return await common_utils.show_main_menu(update, context, "Календарь временно недоступен. Попробуйте позже.")
    events = sorted((event for event in events if future_owned(event, update.effective_chat.id)), key=lambda e: interval(e)[0])
    if not events:
        return await common_utils.show_main_menu(update, context, "Нет предстоящих записей для переноса.")
    context.user_data[c.UD_RESCHEDULE] = {}
    return await _render(update, context, "source", [(_appointment_label(e), deepcopy(e)) for e in events])


async def _dates(update, context):
    data = context.user_data[c.UD_RESCHEDULE]
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    found = await calendar.get_free_slots_for_date_range(
        today, today + dt.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1),
        **common_utils.calendar_availability_options(context),
    )
    days = sorted(day for day, slots in found.items() if any(suitable_slot(data["source"], s) for s in slots))
    return await _render(update, context, "date", [(format_booking_date(day), day) for day in days])


async def begin_reschedule_for_event(update, context, event):
    """Skip source selection for a freshly read, future owned appointment."""
    if not future_owned(event, update.effective_chat.id):
        return await common_utils.show_main_menu(update, context, "Эта встреча уже недоступна. Откройте «Мои записи».")
    common_utils.clear_user_conversation_data(context)
    context.user_data[c.UD_RESCHEDULE] = {"source": deepcopy(event)}
    return await _dates(update, context)


async def _times(update, context):
    data = context.user_data[c.UD_RESCHEDULE]
    slots = [s for s in await calendar.get_free_slots(
        data["date"], recommendation_excluded_event_id=data["source"]["id"],
        **common_utils.calendar_availability_options(context),
    ) if suitable_slot(data["source"], s)]
    slots.sort(key=lambda s: (not s.get("recommended", False), s["time_str"]))
    return await _render(update, context, "time",
                         [(s['time_str'], deepcopy(s)) for s in slots])


async def handle_reschedule(update, context):
    query = update.callback_query
    data = context.user_data.get(c.UD_RESCHEDULE)
    parts = (query.data or "").split(":")
    if (not data or len(parts) != 3 or parts[0] != "move" or not data.get("token")
            or not hmac.compare_digest(parts[2], data["token"])
            or data["expires"] < time.monotonic() or parts[1] not in data["actions"]):
        from .start_handlers import recover_expired_action
        return await recover_expired_action(update, context, message="Кнопка переноса устарела. Откройте «Мои записи» заново.")
    action = parts[1]
    value = data["actions"][action]
    data.pop("token")  # Consume before the first await, including Telegram delivery.
    await common_utils.answer_callback_safely(query)
    try:
        if action == "cancel":
            await query.edit_message_text("Перенос отменён. Старая запись не изменена.")
            return await common_utils.show_main_menu(update, context)
        if action == "sources":
            return await begin_reschedule(update, context)
        if action.startswith("page_"):
            return await _render(update, context, data["stage"], data["options"], data["prompt"], page=value)
        if action == "dates":
            return await _dates(update, context)
        if action == "times":
            return await _times(update, context)
        if action.startswith("pick_"):
            if data["stage"] == "source":
                data["source"] = value
                return await _dates(update, context)
            if data["stage"] == "date":
                data["date"] = value
                return await _times(update, context)
            if data["stage"] == "time":
                data["slot"] = value
                return await _render(update, context, "confirm", [])
        if action == "confirm" and data["stage"] == "confirm":
            service = context.bot_data["scheduler_service"]
            # Read preference before Calendar mutation, never fail a completed
            # transfer merely because its display preference cannot be read.
            client_timezone = read_context_timezone(context, update.effective_chat.id)
            try:
                await query.edit_message_text("Переношу встречу…\nСтарая запись сохраняется до закрепления нового времени.")
            except TelegramError:
                logger.warning("Could not show reschedule progress.")
            result = await service.reschedule_appointment(update.effective_chat.id, data["source"], data["slot"])
            result_message = result.message
            if result.status == "success" and client_timezone != DEFAULT_TIMEZONE.zone:
                new = {"start": data["slot"]["start_obj"], "end": data["slot"]["end_obj"]}
                result_message = ("✅ Встреча перенесена\n\n"
                                  f"Было:\n{_appointment_moment(data['source'], client_timezone)}\n\n"
                                  f"Теперь:\n{_appointment_moment(new, client_timezone)}\n\n"
                                  "Перенесена только эта встреча. Регулярное расписание, если оно есть, не изменилось.")
            common_utils.clear_user_conversation_data(context)
            # Calendar work is finished independently of whether Telegram accepts this edit.
            notifications = context.bot_data.get("notifications")
            if notifications is None and result.status == "success":
                await notify_reschedule(context.bot, update.effective_chat.id, result)
            try:
                await query.edit_message_text(result_message)
            except TelegramError:
                logger.warning("Could not edit reschedule confirmation; sending a new message.")
                if notifications is not None and result.status in ("success", "unchanged", "review"):
                    await notify_reschedule(context.bot, update.effective_chat.id, result,
                                            notifications=notifications, include_client=True)
                    return State.CHOOSING
                return await common_utils.show_main_menu(update, context, result_message)
            if notifications is not None and result.status in ("success", "unchanged", "review"):
                await notify_reschedule(context.bot, update.effective_chat.id, result, notifications=notifications)
            return await common_utils.show_main_menu(update, context)
    except (RescheduleRejected, ClientDeletionBusyError, booking_policy.BookingRestricted) as error:
        return await common_utils.show_main_menu(update, context, str(error))
    except calendar.CalendarServiceError:
        return await common_utils.show_main_menu(update, context, "Календарь временно недоступен. Попробуйте позже; бот не отменял старую запись.")
    except DatabaseOperationError:
        logger.error("Reschedule requires review: durable intent is unavailable or inconsistent.")
        return await common_utils.show_main_menu(update, context,
            "Перенос требует проверки. Не повторяйте действие; свяжитесь с терапевтом, чтобы проверить записи.")
    except SQLAlchemyError:
        logger.error("Reschedule interrupted by a database error; check durable intent on recovery.")
        return await common_utils.show_main_menu(update, context,
            "Не удалось завершить проверку переноса. Не повторяйте действие сразу: бот проверит незавершённую операцию.")
    return State.RESCHEDULING
