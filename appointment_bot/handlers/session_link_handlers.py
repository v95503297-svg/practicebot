"""Private, restart-safe access to the client's current video-session link."""

import logging

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, MessageHandler, filters

from .. import texts
from ..session_links import SessionLinkRejected
from . import common_utils
from .states import State


logger = logging.getLogger(__name__)
CALLBACK_PATTERN = r"^session_link:"
UNAVAILABLE = "Не удалось получить ссылку на видеосессию. Попробуйте позже или свяжитесь с терапевтом."


def entry_handlers():
    return [MessageHandler(filters.Text([texts.SESSION_LINK_TEXT]), show_session_link),
            CallbackQueryHandler(handle_session_link, pattern=CALLBACK_PATTERN)]


async def _private(update):
    user, chat = update.effective_user, update.effective_chat
    if user and chat and chat.type == "private" and chat.id == user.id and user.id > 0:
        return True
    if update.callback_query:
        await update.callback_query.answer("Видеосессия доступна только в личном чате с ботом.", show_alert=True)
    elif update.message:
        await update.message.reply_text("Видеосессия доступна только в личном чате с ботом.")
    return False


async def _answer(query):
    if query:
        try:
            await query.answer()
        except TelegramError:
            # A stale Telegram callback may still open a freshly authorized
            # current link. Never log Telegram exception bodies containing URLs.
            logger.debug("session_link_callback_answer_failed")


async def show_session_link(update, context):
    if not await _private(update) or not update.effective_message:
        return None
    if not update.callback_query and not update.message:
        return None  # Editing a previously sent menu label is not a new action.
    await _answer(update.callback_query)
    common_utils.clear_user_conversation_data(context)
    service = context.bot_data.get("session_link_service")
    url = None
    try:
        if service is None:
            text = UNAVAILABLE
        else:
            # No cached profile/link, no Calendar read and no booking required.
            url = service.get_for_client(update.effective_user.id)
            text = ("🎥 Ваша видеосессия\n\nВ начале встречи нажмите «Подключиться». "
                    "Ссылка сохранена для вас — не передавайте её другим."
                    if url else "🎥 Видеосессия\n\nСсылки пока нет. Уточните у терапевта через «Контакты».")
    except SessionLinkRejected as error:
        text = str(error)  # The service exposes only deliberately safe rejections.
    except SQLAlchemyError as error:
        logger.warning("session_link_read_failed error_type=%s", type(error).__name__)
        text = UNAVAILABLE
    navigation = [
        [InlineKeyboardButton(texts.CONTACT_DETAILS_TEXT, callback_data="session_link:contact")],
        [InlineKeyboardButton("⬅️ К настройкам", callback_data="session_link:settings")],
    ]
    rows = ([[InlineKeyboardButton("Подключиться", url=url)]] if url else []) + navigation
    try:
        # An old reminder can be opened over any submenu. Inline markup does not
        # replace its reply keyboard, so retire those unrelated controls first.
        await update.effective_message.reply_text("🎥 Видеосессия", reply_markup=ReplyKeyboardRemove())
        await update.effective_message.reply_text(
            text, reply_markup=InlineKeyboardMarkup(rows), parse_mode=None,
            disable_web_page_preview=True, protect_content=True,
        )
    except TelegramError as error:
        logger.warning("session_link_send_failed error_type=%s", type(error).__name__)
        # Do not let the shared error handler log a request carrying a private
        # URL; any failure to send the safe fallback is likewise redacted.
        try:
            await update.effective_message.reply_text(
                UNAVAILABLE, reply_markup=InlineKeyboardMarkup(navigation), parse_mode=None,
                disable_web_page_preview=True, protect_content=True,
            )
        except TelegramError:
            logger.warning("session_link_fallback_send_failed")
    # Inline Back restores the settings keyboard. Old typed profile actions and
    # globally routed main-menu labels remain compatible.
    return State.EDIT_INFO_MENU


async def handle_session_link(update, context):
    if not await _private(update):
        return None
    query = update.callback_query
    if not query or not query.message or query.data not in {
        "session_link:open", "session_link:contact", "session_link:menu", "session_link:profile", "session_link:settings",
    }:
        if query:
            await query.answer("Кнопка недействительна. Откройте «Мой профиль» → «Мои настройки» → «Видеосессия».", show_alert=True)
        return None
    if query.data == "session_link:open":
        return await show_session_link(update, context)
    await _answer(query)
    if query.data == "session_link:settings":
        from .profile_edit_handlers import show_settings
        return await show_settings(update, context)
    if query.data == "session_link:profile":
        from .profile_edit_handlers import _display_user_info_menu
        common_utils.clear_user_conversation_data(context, full_clear=True)
        return await _display_user_info_menu(update, context)
    if query.data == "session_link:contact":
        from .feedback_handlers import show_contact_menu
        return await show_contact_menu(update, context)
    return await common_utils.show_main_menu(update, context)
