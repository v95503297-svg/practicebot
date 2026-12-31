"""Регистрация пользователя и изменение имени/Telegram-контакта."""

import logging
from typing import Any, Dict, Optional

from dependency_injector.wiring import Provide, inject
from telegram import Update
from telegram.ext import ContextTypes

from .. import bot_keyboards as keyboards
from .. import texts
from ..config import MAX_NAME_LENGTH, MIN_NAME_LENGTH
from ..containers import Container
from ..database import Database
from ..database_models import Client
from ..repositories import ClientRepository
from . import appointment_handlers, common_utils
from . import constants as c
from .profile_edit_handlers import show_settings
from .states import State

logger = logging.getLogger(__name__)


async def _return_to_profile_data(update, context):
    from .client_data_handlers import show_menu
    return await show_menu(update, context)


def _available_telegram_contact(update: Update) -> Optional[str]:
    """Read the sender's own public username, never the bot callback message."""
    username = getattr(getattr(update, "effective_user", None), "username", None)
    if isinstance(username, str) and common_utils.is_valid_telegram_username(username):
        return f"https://t.me/{username}"
    return None


@inject
async def ensure_booking_profile(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                 *, action: str = c.ACTION_BOOKING,
                                 db: Database = Provide[Container.db]) -> Optional[State]:
    """Require a saved name, not a public username, for either booking type."""
    if action not in c.BOOKING_ACTIONS:
        raise ValueError("Unsupported booking continuation")
    available_contact = _available_telegram_contact(update)
    if (context.user_data.get(c.UD_NAME) and context.user_data.get(c.UD_TELEGRAM_CONTACT) is None
            and available_contact):
        with db.get_session() as session:
            repo = ClientRepository(session)
            client = repo.get_by_id(update.effective_chat.id)
            if client is not None:
                # A manually saved alternative contact takes precedence. Update
                # the cache only after the optional contact has been committed.
                saved_contact = client.telegram_contact
                if saved_contact is None:  # An empty string records a deliberate removal or skip.
                    saved_contact = client.telegram_contact = available_contact
                    repo.save(client)
                context.user_data[c.UD_TELEGRAM_CONTACT] = saved_contact
    if not context.user_data.get(c.UD_NAME):
        state, prompt = State.NAME, texts.MSG_ENTER_NAME_FOR_SESSION_PROMPT
    else:
        context.user_data.pop(c.UD_PENDING_DETAILS, None)
        return None
    # Keep the continuation even if Telegram cannot display the next prompt.
    context.user_data[c.UD_PENDING_DETAILS] = {c.PD_ACTION: action}
    message = update.message or update.callback_query.message
    await message.reply_text(prompt, reply_markup=keyboards.back_keyboard())
    return state


async def _continue_booking(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str) -> State:
    try:
        if action == c.ACTION_SUBSCRIPTION:
            from .subscription_handlers import initiate_subscription_creation
            return await initiate_subscription_creation(update, context)
        return await appointment_handlers.initiate_date_selection_for_booking(update, context)
    except Exception:
        # The profile commit already succeeded, but PTB keeps the previous input
        # state if the next screen fails. Preserve its intended continuation.
        context.user_data[c.UD_PENDING_DETAILS] = {c.PD_ACTION: action}
        raise


async def _handle_name_special_inputs(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        name_input: str,
        chat_id: int,
        pending_details: Dict[str, Any]
) -> Optional[State]:
    """Обрабатывает специальные вводы в handle_name."""
    from .start_handlers import start_choice

    if common_utils.text_is_restart_command(name_input):
        common_utils.clear_user_conversation_data(context, chat_id, full_clear=True)
        start_bot_func = context.bot_data.get('start_bot_func')
        if start_bot_func:
            return await start_bot_func(update, context)
        logger.error("start_bot_func не найден в bot_data!")
        await update.message.reply_text(texts.MSG_ERROR_GENERAL, reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING

    if name_input == texts.BACK_BUTTON_TEXT:
        context.user_data.pop(c.UD_PENDING_DETAILS, None)

        if pending_details.get(c.PD_EDITING_NAME_FLAG, False):
            return await _return_to_profile_data(update, context)
        if (pending_details.get(c.PD_ACTION) == c.ACTION_SUBSCRIPTION
                and context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO) == "settings"):
            return await show_settings(update, context)
        else:
            await update.message.reply_text(texts.MSG_INPUT_CANCELED_CHOOSE_ACTION,
                                            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
            return State.CHOOSING

    known_buttons = texts.MAIN_MENU_OPTIONS_TEXTS + texts.LEGACY_MAIN_MENU_TEXTS + \
                    [texts.BOOK_SESSION_TEXT, texts.CANCEL_SESSION_TEXT, texts.VIEW_SESSIONS_TEXT,
                     texts.EDIT_NAME_TEXT, texts.EDIT_CONTACT_TEXT, texts.DELETE_ME_TEXT, texts.RESTART_BUTTON_TEXT]
    if name_input in known_buttons:
        if pending_details:
            context.user_data[c.UD_PENDING_DETAILS] = pending_details
        return await start_choice(update, context)

    return None


def _is_valid_name_format(name_input: str) -> bool:
    return MIN_NAME_LENGTH <= len(name_input) <= MAX_NAME_LENGTH


async def _route_after_name_saved(update: Update, context: ContextTypes.DEFAULT_TYPE, name_input: str,
                                  pending_details: Dict[str, Any]) -> State:
    action_to_perform = pending_details.get(c.PD_ACTION)

    if not pending_details.get(c.PD_EDITING_NAME_FLAG, False) and action_to_perform not in c.BOOKING_ACTIONS:
        context.user_data.pop(c.UD_PENDING_DETAILS, None)

    if pending_details.get(c.PD_EDITING_NAME_FLAG, False):
        await update.message.reply_text(texts.MSG_NAME_UPDATED.format(name=name_input))
        return await _return_to_profile_data(update, context)

    if action_to_perform in c.BOOKING_ACTIONS:
        return await _continue_booking(update, context, action_to_perform)
    elif action_to_perform == c.ACTION_MANAGE_INFO:
        return await show_settings(update, context)
    elif action_to_perform == c.ACTION_CANCELLATION:
        return await appointment_handlers.initiate_cancel_flow(update, context)
    elif action_to_perform in [c.ACTION_CHECK_SESSIONS_MAIN_MENU, c.ACTION_VIEW_SESSIONS_SUBMENU]:
        return await appointment_handlers.handle_check_sessions(update, context, from_submenu=(
                action_to_perform == c.ACTION_VIEW_SESSIONS_SUBMENU))
    else:
        await update.message.reply_text(texts.MSG_NAME_THANKS_SAVED.format(name=name_input),
                                        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING


@inject
async def handle_name(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db]
) -> State:
    if not await common_utils.require_private_chat(update):
        return None
    if not (update.effective_chat and update.message and update.message.text):
        if update.message:
            await update.message.reply_text(
                texts.MSG_INPUT_ERROR_DEFAULT,
                reply_markup=keyboards.back_keyboard(),
            )
        return State.NAME

    chat_id: int = update.effective_chat.id
    name_input: str = update.message.text.strip()

    await common_utils.ensure_user_data_loaded(chat_id, context)
    pending_details = context.user_data.get(c.UD_PENDING_DETAILS, {})

    next_state = await _handle_name_special_inputs(update, context, name_input, chat_id, pending_details)
    if next_state is not None:
        return next_state

    if not _is_valid_name_format(name_input):
        await update.message.reply_text(texts.MSG_NAME_LENGTH_ERROR, reply_markup=keyboards.back_keyboard())
        return State.NAME

    session = db.get_session()
    try:
        repo = ClientRepository(session)
        client = repo.get_by_id(chat_id) or Client(chat_id=chat_id)
        client.name = name_input

        available_contact = _available_telegram_contact(update)
        if available_contact and client.telegram_contact is None:
            client.telegram_contact = available_contact
        # Avoid a post-commit SELECT while keeping the cache commit-dependent.
        saved_contact = client.telegram_contact
        repo.save(client)
    finally:
        session.close()

    context.user_data[c.UD_NAME] = name_input
    context.user_data[c.UD_TELEGRAM_CONTACT] = saved_contact
    current_pending_details = context.user_data.get(c.UD_PENDING_DETAILS, pending_details)
    return await _route_after_name_saved(update, context, name_input, current_pending_details)


async def _handle_tg_username_back_logic(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        pending_details: Dict[str, Any]
) -> State:
    if pending_details.get(c.PD_EDITING_CONTACT_FLAG, False):
        context.user_data.pop(c.UD_PENDING_DETAILS, None)
        return await _return_to_profile_data(update, context)

    if pending_details.get(c.PD_ACTION) in c.BOOKING_ACTIONS:
        from .start_handlers import show_booking_menu
        return await show_booking_menu(update, context)
    return await common_utils.show_main_menu(update, context, texts.MSG_TG_CONTACT_INPUT_CANCELED)


def _validate_and_clean_tg_username_input(text_input: str) -> Optional[str]:
    cleaned_username = text_input[1:] if text_input.startswith('@') else text_input
    if common_utils.is_valid_telegram_username(cleaned_username):
        return cleaned_username
    return None


async def _route_after_tg_username_processed(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        user_name_for_save: str, final_telegram_contact: Optional[str],
        pending_details: Dict[str, Any]
) -> State:
    action_to_perform = pending_details.get(c.PD_ACTION)
    context.user_data[c.UD_TELEGRAM_CONTACT] = final_telegram_contact
    context.user_data.pop(c.UD_PENDING_DETAILS, None)

    if pending_details.get(c.PD_EDITING_CONTACT_FLAG, False):
        await update.message.reply_text(texts.MSG_TG_CONTACT_UPDATED if final_telegram_contact else "Контакт удалён из профиля.")
        return await _return_to_profile_data(update, context)

    if action_to_perform in c.BOOKING_ACTIONS:
        return await _continue_booking(update, context, action_to_perform)
    elif action_to_perform == c.ACTION_MANAGE_INFO:
        return await show_settings(update, context)
    elif action_to_perform == c.ACTION_GO_TO_MAIN_MENU:
        await update.message.reply_text(texts.MSG_NAME_THANKS_SAVED.format(name=user_name_for_save),
                                        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING
    else:
        status_text = "установлен" if final_telegram_contact else "пропущен"
        await update.message.reply_text(texts.MSG_TG_CONTACT_SET_OR_SKIPPED.format(status=status_text),
                                        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING


@inject
async def handle_tg_username_input(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db]
) -> State:
    if not await common_utils.require_private_chat(update):
        return None
    pending_details = context.user_data.get(c.UD_PENDING_DETAILS, {})
    editing = bool(pending_details.get(c.PD_EDITING_CONTACT_FLAG))
    if not (update.effective_chat and update.message and update.message.text):
        if update.message:
            await update.message.reply_text(
                texts.MSG_INPUT_ERROR_DEFAULT,
                reply_markup=keyboards.contact_input_keyboard(editing=editing),
            )
        return State.TG_USERNAME_INPUT

    chat_id: int = update.effective_chat.id
    text_input: str = update.message.text.strip()

    await common_utils.ensure_user_data_loaded(chat_id, context)
    user_name_for_save = context.user_data.get(c.UD_NAME)

    if not user_name_for_save:
        await update.message.reply_text(texts.MSG_ERROR_CRITICAL_NO_USER_NAME,
                                        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        common_utils.clear_user_conversation_data(context, chat_id, full_clear=True)
        return State.CHOOSING

    if common_utils.text_is_restart_command(text_input):
        common_utils.clear_user_conversation_data(context, chat_id, full_clear=True)
        start_bot_func = context.bot_data.get('start_bot_func')
        if start_bot_func:
            return await start_bot_func(update, context)
        await update.message.reply_text(texts.MSG_ERROR_GENERAL, reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING

    skip = text_input == texts.SKIP_USERNAME_TEXT
    if text_input == texts.BACK_BUTTON_TEXT or (editing and skip):
        # An old "skip" keyboard must never silently erase a saved address.
        return await _handle_tg_username_back_logic(update, context, pending_details)
    if skip or (editing and text_input == texts.CLEAR_CONTACT_TEXT):
        final_telegram_contact = ""
    else:
        cleaned_username = _validate_and_clean_tg_username_input(text_input)
        if cleaned_username is None:
            await update.message.reply_text(texts.MSG_TG_CONTACT_INVALID_FORMAT_PROMPT,
                                            reply_markup=keyboards.contact_input_keyboard(editing=editing))
            return State.TG_USERNAME_INPUT

        final_telegram_contact = f"https://t.me/{cleaned_username}"

    session = db.get_session()
    try:
        repo = ClientRepository(session)
        client = repo.get_by_id(chat_id)
        if client:
            if skip and client.telegram_contact:
                final_telegram_contact = client.telegram_contact
            elif client.telegram_contact != final_telegram_contact:
                client.telegram_contact = final_telegram_contact
                repo.save(client)
    finally:
        session.close()

    if client is None:
        # No success response or registered-looking cache for a removed profile.
        common_utils.clear_user_conversation_data(context, full_clear=True)
        action = pending_details.get(c.PD_ACTION)
        context.user_data[c.UD_PENDING_DETAILS] = {
            c.PD_ACTION: action if action in c.BOOKING_ACTIONS else c.ACTION_MANAGE_INFO,
        }
        await update.message.reply_text(texts.MSG_ENTER_NAME_PROMPT, reply_markup=keyboards.back_keyboard())
        return State.NAME
    return await _route_after_tg_username_processed(update, context, user_name_for_save, final_telegram_contact,
                                                    pending_details)
