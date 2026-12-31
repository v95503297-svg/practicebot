"""Restart-safe read-only entry points; mutations keep existing confirmations."""

from io import BytesIO
from datetime import datetime
import logging
import re

from sqlalchemy.exc import SQLAlchemyError
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler

from .. import bot_keyboards, google_calendar_services as calendar, texts
from ..appointment_cards import appointment_ics, appointment_reference, format_appointment_card
from ..database_models import Client
from ..config import DEFAULT_TIMEZONE
from ..repositories import DatabaseOperationError
from ..client_timezones import read_context_timezone
from ..rescheduling import future_owned
from . import common_utils, constants as c
from .states import State

CALLBACK = re.compile(r"^appointment:(open|cancel|move|calendar|list):([0-9a-f]{24})$")
EXPIRED = "Эта встреча уже изменилась или недоступна. Откройте актуальный список «Мои записи»."
logger = logging.getLogger(__name__)


def _history_suffix(db, chat_id, event):
    """The existing upcoming card shows moves without a second history menu."""
    from .. import meeting_history
    try:
        found = meeting_history.detail_for_event(db, chat_id, event, now=datetime.now(DEFAULT_TIMEZONE))
    except (DatabaseOperationError, SQLAlchemyError, meeting_history.HistoryConflict):
        logger.warning("appointment_card_history_unavailable")
        return "\n\nИстория изменений временно недоступна. Данные встречи показаны из календаря."
    moves = [change for change in found.changes if change.action == "rescheduled"] if found else []
    if not moves:
        return ""
    lines = ["", "Изменения времени встречи:"]
    for change in moves[-3:]:
        if change.old_start is not None and change.new_start is not None:
            old = change.old_start.astimezone(DEFAULT_TIMEZONE)
            new = change.new_start.astimezone(DEFAULT_TIMEZONE)
            lines.append(f"{old:%d.%m.%Y %H:%M} → {new:%d.%m.%Y %H:%M}")
    if len(moves) > 3:
        lines.append(f"Показаны последние 3 переноса из {len(moves)}.")
    return "\n".join(lines)


def entry_handlers():
    return [CallbackQueryHandler(handle_card, pattern=r"^appointment:")]


async def handle_card(update, context):
    query, user, chat = update.callback_query, update.effective_user, update.effective_chat
    if not query:
        return None
    if not user or not chat or chat.type != "private" or chat.id != user.id:
        await query.answer("Встречи доступны только в личном чате с ботом.", show_alert=True)
        return None
    match = CALLBACK.fullmatch(query.data or "")
    if not match or not query.message:
        await query.answer("Кнопка недействительна. Откройте «Мои записи».", show_alert=True)
        return None
    if not getattr(query.message, "is_accessible", True):
        from .start_handlers import recover_expired_action
        return await recover_expired_action(update, context, message=EXPIRED)
    # Access/pending guards are registered before this handler in main. Reload
    # the profile, rather than trusting a name left in an old conversation.
    common_utils.clear_user_conversation_data(context, full_clear=True)
    try:
        with context.bot_data["db"].get_session() as session:
            client = session.get(Client, user.id)
            if client:
                context.user_data[c.UD_NAME] = client.name
                context.user_data[c.UD_TELEGRAM_CONTACT] = client.telegram_contact
        await common_utils.answer_callback_safely(query)
        if not context.user_data.get(c.UD_NAME):
            return await common_utils.show_main_menu(
                update, context, "Профиль не найден. Нажмите /start, чтобы снова представиться боту.",
            )
        # A saved card or reminder can be opened over any reply-keyboard menu.
        # Editing its inline controls does not retire that menu's old Back or
        # profile actions, so restore globally routed controls on every entry.
        await query.message.reply_text(
            texts.VIEW_SESSIONS_TEXT, reply_markup=bot_keyboards.main_menu_keyboard(chat.id),
        )
        action, reference = match.groups()
        if action == "list":
            from .appointment_handlers import handle_check_sessions
            return await handle_check_sessions(update, context)
        matches = [event for event in await calendar.get_raw_user_appointments(user.id)
                   if future_owned(event, user.id) and appointment_reference(event, user.id) == reference]
        if len(matches) != 1:
            return await common_utils.show_main_menu(update, context, EXPIRED)
        event = matches[0]
        if action == "cancel":
            from .cancellation_handlers import show_cancel_preview_for_selection
            return await show_cancel_preview_for_selection(update, context, {
                "event_id": event["id"], "etag": event["etag"],
                "start_iso": event["start"]["dateTime"], "details": "Встреча",
                "booking_origin": event.get("extendedProperties", {}).get("private", {}).get("booking_origin", ""),
            })
        if action == "move":
            from .reschedule_handlers import begin_reschedule_for_event
            return await begin_reschedule_for_event(update, context, event)
        if action == "calendar":
            document = BytesIO(appointment_ics(event, user.id))
            await context.bot.send_document(
                chat_id=user.id, document=document, filename="appointment.ics",
                caption="Это копия встречи, а не синхронизация. После переноса или отмены обновите личный календарь вручную.",
            )
            return State.VIEWING_APPOINTMENTS
        try:
            await query.edit_message_text(format_appointment_card(event, read_context_timezone(context, user.id)) + _history_suffix(context.bot_data["db"], user.id, event),
                                          reply_markup=bot_keyboards.appointment_card_keyboard(reference))
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                raise
        return State.VIEWING_APPOINTMENTS
    except calendar.CalendarServiceError:
        return await common_utils.show_main_menu(update, context, texts.MSG_CALENDAR_UNAVAILABLE)
    except (SQLAlchemyError, DatabaseOperationError):
        return await common_utils.show_main_menu(update, context, "Не удалось проверить профиль. Попробуйте позже.")
