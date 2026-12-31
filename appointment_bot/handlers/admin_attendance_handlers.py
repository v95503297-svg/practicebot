"""Exception-only attendance in a private appointment card; never Calendar writes."""

from ..config import SCHEDULE_LABEL
import datetime as dt
import hmac
import logging
import re
import secrets
import time

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler
from sqlalchemy.exc import SQLAlchemyError

from ..attendance import AttendanceConflict, AttendanceError, AttendanceUnavailable
from ..admin_booking import AdminBookingRejected
from ..repositories import DatabaseOperationError
from ..config import DEFAULT_TIMEZONE
from ..google_calendar_client import CalendarServiceError
from . import admin_panel_handlers as panel, common_utils
from .constants import UD_ADMIN_ATTENDANCE, UD_ADMIN_SECTION
from .states import State

logger = logging.getLogger(__name__)
CALLBACK_PATTERN = r"^admin_attendance:"
TTL = 600


async def _display(update, context, data, text, controls):
    if context.user_data.get(UD_ADMIN_ATTENDANCE) is not data or not await panel.authorize(update):
        return None
    token = secrets.token_hex(8)
    data.update(token=token, expires=time.monotonic() + TTL, actions={action for action, _ in controls})
    markup = InlineKeyboardMarkup([[Button(label, callback_data=f"admin_attendance:{action}:{token}")]
                                  for action, label in controls])
    query = update.callback_query
    try:
        if query and getattr(query.message, "has_protected_content", False) is True:
            try:
                await query.edit_message_text(text, reply_markup=markup, parse_mode=None, disable_web_page_preview=True)
            except BadRequest as error:
                if "message is not modified" not in str(error).lower():
                    raise
            data["message_id"] = query.message.message_id
        else:
            message = await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=None, protect_content=True, disable_web_page_preview=True,
            )
            data["message_id"] = message.message_id
    except TelegramError:
        # The database may already contain the mark. Do not claim it failed or
        # retry a write. A fresh entry reads the committed version after restart.
        data.pop("token", None)
        logger.warning("attendance_card_display_failed")
    return State.ADMIN_PANEL


async def _show(update, context, data, *, notice="", snapshot=None):
    if snapshot is None:
        snapshot = await context.bot_data["attendance_service"].get_event(data["admin_id"], data["event_id"])
    if context.user_data.get(UD_ADMIN_ATTENDANCE) is not data:
        return None
    data["snapshot"] = snapshot
    start, end = (dt.datetime.fromisoformat(value).astimezone(DEFAULT_TIMEZONE)
                  for value in (snapshot.start, snapshot.end))
    name = " ".join(snapshot.name.split())[:200]
    text = (f"📅 {name}\n{start:%d.%m.%Y · %H:%M} — {end:%H:%M}"
            + (f" ({end:%d.%m.%Y})" if end.date() != start.date() else "")
            + f"\nВремя · {SCHEDULE_LABEL}.\n"
            + ("Запись через Alter." if snapshot.source == "alter" else "Запись через бота.") + "\n\n")
    controls = []
    if snapshot.no_show:
        text += "Отмечено: клиент не пришёл. В статистике эта встреча учитывается как пропуск."
        controls.append(("undo", "↩️ Убрать отметку"))
    elif snapshot.can_mark:
        text += "Встреча предполагается состоявшейся. Подтверждать её не нужно. Если клиент не пришёл, отметьте это ниже."
        controls.append(("mark", "Клиент не пришёл"))
    else:
        text += "Время встречи ещё не закончилось. Отметить пропуск можно после её окончания."
    text += "\n\nСобытие в Google Calendar и регулярное расписание не меняются. Клиенту уведомление не отправляется."
    if notice:
        text += "\n\n" + notice
    controls.append(("back", "⬅️ К карточке клиента" if data.get("return_client") else "⬅️ К встречам дня"))
    return await _display(update, context, data, text, controls)


async def _failure(update, context, data, error):
    data.pop("snapshot", None)
    if isinstance(error, AttendanceUnavailable):
        text = "Эта встреча удалена или больше не распознаётся как клиентская. Вернитесь в расписание."
        controls = []
    elif isinstance(error, AttendanceConflict):
        text = "Встреча или отметка изменилась. Откройте карточку заново, чтобы увидеть актуальные сведения."
        controls = [("view", "Открыть карточку заново")]
    else:
        text = ("Не удалось проверить актуальные сведения. Если вы уже нажали отметку, она могла сохраниться. "
                "Откройте карточку заново — бот прочитает её состояние.")
        controls = [("view", "Повторить загрузку карточки")]
        logger.warning("attendance_card_read_failed error_type=%s", type(error).__name__)
    controls.append(("back", "⬅️ К карточке клиента" if data.get("return_client") else "⬅️ К встречам дня"))
    return await _display(update, context, data, text, controls)


async def begin_for_event(update, context, event_id, *, return_day, return_page=0, direct=True,
                          open_client=False, return_client=None):
    """Internal entry from a message-bound, freshly issued schedule selection."""
    if not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    data = {"admin_id": update.effective_user.id, "event_id": event_id,
            "return_day": return_day, "return_page": return_page, "direct": direct,
            "open_client": open_client, "return_client": return_client}
    context.user_data[UD_ADMIN_ATTENDANCE] = data
    context.user_data[UD_ADMIN_SECTION] = "schedule"
    try:
        if open_client:
            snapshot = await context.bot_data["attendance_service"].get_event(data["admin_id"], event_id)
            if context.user_data.get(UD_ADMIN_ATTENDANCE) is not data:
                return None
            if snapshot.source == "bot" and type(snapshot.client_id) is int and snapshot.client_id > 0:
                from ..client_card import check_access
                from .admin_client_card_handlers import begin_for_client
                try:
                    profile = check_access(context.bot_data["db"], data["admin_id"], snapshot.client_id)
                except AdminBookingRejected:
                    pass  # No profile: still allow the independent attendance card.
                else:
                    return await begin_for_client(update, context, profile["client"], return_schedule={
                        "day": return_day, "page": return_page, "direct": direct, "event_id": event_id})
            return await _show(update, context, data, snapshot=snapshot)
        return await _show(update, context, data)
    except (AttendanceUnavailable, AttendanceConflict, DatabaseOperationError, SQLAlchemyError, CalendarServiceError, AdminBookingRejected) as error:
        return await _failure(update, context, data, error)


async def attendance_callback(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    data = context.user_data.get(UD_ADMIN_ATTENDANCE)
    parts = (query.data or "").split(":") if query else []
    valid = (query is not None and query.message is not None and len(parts) == 3
             and parts[0] == "admin_attendance" and re.fullmatch(r"[0-9a-f]{16}", parts[2])
             and isinstance(data, dict) and data.get("admin_id") == update.effective_user.id
             and isinstance(data.get("token"), str) and hmac.compare_digest(data["token"], parts[2])
             and data.get("expires", 0) > time.monotonic()
             and data.get("message_id") == query.message.message_id
             and parts[1] in data.get("actions", ()))
    if not valid:
        if query:
            await query.answer("Кнопка устарела. Откройте встречу в расписании заново.", show_alert=True)
        return None
    action = parts[1]
    data.pop("token")  # One use, before any asynchronous acknowledgement or write.
    await common_utils.answer_callback_safely(query)
    if context.user_data.get(UD_ADMIN_ATTENDANCE) is not data:
        return None
    if action == "back":
        if data.get("return_client"):
            from .admin_client_card_handlers import begin_for_client
            try:
                return await begin_for_client(update, context, data["return_client"], return_schedule={
                    "day": data["return_day"], "page": data["return_page"], "direct": data["direct"],
                    "event_id": data["event_id"]})
            except (AdminBookingRejected, DatabaseOperationError, SQLAlchemyError):
                # The profile may have been deleted while the attendance card was open.
                pass
        from .admin_week_handlers import show_day
        return await show_day(update, context, data["return_day"], page=data["return_page"], direct=data["direct"])
    if action == "view":
        # Re-resolve the current event owner, preserving the intended card.
        # A retry only reads: it must never repeat an uncertain attendance write.
        return await begin_for_event(
            update, context, data["event_id"], return_day=data["return_day"],
            return_page=data["return_page"], direct=data["direct"],
            open_client=data.get("open_client", False), return_client=data.get("return_client"),
        )
    try:
        if action in ("mark", "undo"):
            preview = data.pop("snapshot")
            await context.bot_data["attendance_service"].set_no_show(
                data["admin_id"], data["event_id"], expected_version=preview.version,
                expected_calendar_key=preview.calendar_key,
                expected_start=preview.start, expected_end=preview.end, expected_identity=preview.identity,
                no_show=action == "mark",
            )
            if context.user_data.get(UD_ADMIN_ATTENDANCE) is not data:
                return None
        return await _show(update, context, data,
            notice="✅ Пропуск отмечен." if action == "mark" else "✅ Отметка убрана." if action == "undo" else "")
    except (AttendanceUnavailable, AttendanceConflict, AttendanceError, CalendarServiceError) as error:
        return await _failure(update, context, data, error)


def entry_handlers():
    return [CallbackQueryHandler(attendance_callback, pattern=CALLBACK_PATTERN)]
