"""Фасад и маршрутизация сценариев управления записями."""

from telegram import Update
from telegram.ext import ContextTypes

from .. import bot_keyboards as keyboards
from .. import google_calendar_services as gc_services
from .. import texts
from ..booking_presentation import appointment_page, format_appointments_page
from ..client_timezones import read_context_timezone
from sqlalchemy.exc import SQLAlchemyError
from ..repositories import DatabaseOperationError
from . import common_utils
from . import constants as c
from . import subscription_handlers
from .booking_handlers import (
    handle_date_callback,
    handle_manual_date_input,
    handle_time_callback,
    initiate_date_selection_for_booking,
)
from .cancellation_handlers import (
    handle_cancel_callback,
    initiate_cancel_flow,
    request_cancel_all,
)
from .reminder_handlers import (
    handle_reminder_hour_selection,
    handle_reminder_hour_text_input,
    prompt_for_reminder_hours,
)
from .states import State

__all__ = [
    "handle_cancel_callback",
    "handle_check_sessions",
    "handle_date_callback",
    "handle_manage_appointments_menu_choice",
    "handle_my_appointments_action",
    "handle_manual_date_input",
    "handle_reminder_hour_selection",
    "handle_reminder_hour_text_input",
    "handle_time_callback",
    "initiate_cancel_flow",
    "initiate_date_selection_for_booking",
    "prompt_for_reminder_hours",
]


@common_utils.load_user_data
async def handle_check_sessions(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                from_submenu: bool = False, *, page: int = 0) -> State:
    if not update.effective_chat:
        return State.CHOOSING
    if update.message:
        display = update.message.reply_text
    elif update.callback_query and update.callback_query.message:
        display = update.callback_query.edit_message_text
    else:
        return State.CHOOSING
    chat_id = update.effective_chat.id

    if not context.user_data.get(c.UD_NAME):
        await (update.message or update.callback_query.message).reply_text(
            texts.MSG_ENTER_NAME_FOR_VIEW_PROMPT, reply_markup=keyboards.back_keyboard(),
        )
        context.user_data[c.UD_PENDING_DETAILS] = {
            c.PD_ACTION: c.ACTION_VIEW_SESSIONS_SUBMENU if from_submenu else c.ACTION_CHECK_SESSIONS_MAIN_MENU}
        return State.NAME

    common_utils.clear_user_conversation_data(context)
    try:
        client_timezone = read_context_timezone(context, chat_id)
        options_data, _ = await gc_services.get_user_appointments(chat_id)
    except (SQLAlchemyError, DatabaseOperationError):
        await (update.message or update.callback_query.message).reply_text(
            "Не удалось загрузить настройки встреч. Попробуйте открыть «Мои записи» позже.",
            reply_markup=keyboards.main_menu_keyboard(chat_id),
        )
        return State.CHOOSING
    except gc_services.CalendarServiceError:
        await (update.message or update.callback_query.message).reply_text(
            texts.MSG_CALENDAR_UNAVAILABLE,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id)
        )
        return State.CHOOSING
    token = common_utils.issue_action_token(context, c.UD_APPOINTMENTS_MENU_TOKEN)
    view = appointment_page(options_data, page)
    text = format_appointments_page(view, client_timezone=client_timezone)
    await display(
        text, entities=common_utils.heading_entities(text),
        reply_markup=keyboards.my_appointments_keyboard(view.count, token, appointments=view,
                                                       client_timezone=client_timezone),
    )
    return State.VIEWING_APPOINTMENTS


async def handle_my_appointments_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    query = update.callback_query
    if not (query and query.data and query.message):
        return State.VIEWING_APPOINTMENTS
    parts = query.data.split(":", 2)
    if (
        len(parts) != 3
        or parts[0] != "my_appointments"
        or not common_utils.consume_action_token(context, c.UD_APPOINTMENTS_MENU_TOKEN, parts[2])
    ):
        from .start_handlers import recover_expired_action
        return await recover_expired_action(
            update, context, message=texts.MSG_APPOINTMENTS_MENU_EXPIRED,
        )
    await common_utils.answer_callback_safely(query)
    action = parts[1]
    if action == "refresh":
        # No longer issued by the menu; old messages still reload safely.
        return await handle_check_sessions(update, context)
    if action.startswith("page_") and action[5:].isdigit():
        return await handle_check_sessions(update, context, page=int(action[5:]))
    if action == "history":
        from .meeting_history_handlers import begin_client
        return await begin_client(update, context)
    common_utils.clear_user_conversation_data(context)
    if action == "cancel":
        return await initiate_cancel_flow(update, context)
    if action == "cancel_all":
        return await request_cancel_all(update, context, refresh=True, query_answered=True)
    if action == "reschedule":
        from .reschedule_handlers import begin_reschedule
        return await begin_reschedule(update, context)
    await query.edit_message_text("Список записей закрыт.")
    await context.bot.send_message(
        update.effective_chat.id, texts.MSG_CHOOSE_ACTION,
        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
    )
    return State.CHOOSING


@common_utils.load_user_data
async def handle_manage_appointments_menu_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    if not (update.message and update.message.text):
        return State.CHOOSING

    text = update.message.text
    if text == texts.BOOK_SESSION_TEXT:
        return await initiate_date_selection_for_booking(update, context)
    elif text == texts.CANCEL_SESSION_TEXT:
        return await initiate_cancel_flow(update, context)
    elif text == texts.VIEW_SESSIONS_TEXT:
        return await handle_check_sessions(update, context, from_submenu=True)
    elif text == texts.MANAGE_SUBSCRIPTION_TEXT:
        return await subscription_handlers.handle_subscription_menu(update, context)
    elif text == texts.SET_REMINDER_TEXT:
        return await prompt_for_reminder_hours(update, context)
    elif text == texts.BACK_BUTTON_TEXT:
        await update.message.reply_text(texts.MSG_RETURN_TO_MAIN_MENU, reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING
    else:
        await update.message.reply_text(texts.MSG_CHOOSE_OPTION_FROM_MENU,
                                        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING
