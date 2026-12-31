# Файл: appointment_bot/handlers/common_utils.py

import logging
import hmac
import re
import secrets
from typing import Optional
from telegram import MessageEntity, ReplyKeyboardRemove, Update
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes, TypeHandler
from functools import wraps

from .. import texts
from .. import bot_keyboards as keyboards
from ..repositories import ClientRepository
from ..containers import Container
from . import constants as c
from .states import State

logger = logging.getLogger(__name__)


async def require_private_chat(update: Update) -> bool:
    """Reject non-private input without reading or changing any user's state."""
    user, chat = getattr(update, "effective_user", None), getattr(update, "effective_chat", None)
    if user and chat and getattr(chat, "type", None) == "private" and chat.id == user.id and user.id > 0:
        return True
    message = "Бот работает только в личном чате. Откройте его профиль и нажмите «Начать»."
    try:
        if update.callback_query:
            await answer_callback_safely(update.callback_query, message, show_alert=True)
        elif update.message:
            await update.message.reply_text(message, parse_mode=None)
    except Exception:
        # A failed notice cannot open later handler groups. Cancellation is a
        # BaseException and must still reach the application/shutdown caller.
        logger.warning("Private-chat notice unavailable; input remains rejected.")
    return False


def build_private_chat_guard():
    async def guard(update, _context):
        if not await require_private_chat(update):
            raise ApplicationHandlerStop
    return TypeHandler(Update, guard)


async def answer_callback_safely(query, *args, **kwargs) -> None:
    """Best-effort UI acknowledgement; token/access checks belong to the caller."""
    try:
        await query.answer(*args, **kwargs)
    except TelegramError as error:
        # Telegram error text can contain request details; record only its type.
        logger.warning("Could not acknowledge Telegram callback (%s).", type(error).__name__)


def calendar_availability_options(context):
    """Explicit injected availability rules, shared by every client picker."""
    service = getattr(context, "bot_data", {}).get("absence_service")
    return {"absence_service": service} if service is not None else {}


def text_is_restart_command(text: str) -> bool:
    """Проверяет, является ли текст командой перезапуска."""
    return texts.RESTART_BUTTON_TEXT == text or text == "/start"


def clear_user_conversation_data(
        context: ContextTypes.DEFAULT_TYPE,
        chat_id_for_log: Optional[int] = None,
        full_clear: bool = False
):
    """Очищает данные диалога пользователя в context.user_data."""
    keys_to_clear = c.CONVERSATION_KEYS

    if full_clear:
        keys_to_clear += c.PROFILE_KEYS
        logger.info(f"Выполняется полная очистка данных для пользователя {chat_id_for_log}.")

    cleared_keys = []
    if hasattr(context, 'user_data') and context.user_data is not None:
        for key in keys_to_clear:
            if key in context.user_data:
                del context.user_data[key]
                cleared_keys.append(key)

    log_subject = f"пользователя {chat_id_for_log}" if chat_id_for_log else "текущего диалога"
    if cleared_keys:
        logger.debug(f"Данные диалога для {log_subject} очищены (ключи: {', '.join(cleared_keys)}).")
    else:
        logger.debug(f"Данные диалога для {log_subject} уже были пусты.")


def clear_admin_workspace_data(context) -> None:
    """Invalidate hidden admin confirmations without losing parent navigation."""
    data = getattr(context, 'user_data', None)
    if data is not None:
        for key in c.ADMIN_WORKSPACE_KEYS:
            data.pop(key, None)


def heading_entities(text: str) -> list[MessageEntity]:
    """Выделяем заголовок без разметки в пользовательском тексте. Telegram считает UTF-16."""
    title = text.partition("\n")[0]
    if not title:
        return []
    return [MessageEntity(type=MessageEntity.BOLD, offset=0, length=len(title.encode("utf-16-le")) // 2)]


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE,
                         message: str = texts.MSG_CHOOSE_ACTION) -> State:
    """Завершает временный сценарий и возвращает единственное актуальное меню."""
    clear_user_conversation_data(context)
    if update.effective_chat:
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=message,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
    return State.CHOOSING


async def replace_reply_keyboard(update: Update, title: str, *, main_menu: bool = False) -> None:
    """Align a private inline screen with its reply controls, without clearing its draft.

    Editing an old inline message never changes Telegram's lower keyboard. The
    authorized caller chooses the shared main menu for CHOOSING or removes old
    controls while an inline/input flow is active.
    """
    markup = (keyboards.main_menu_keyboard(update.effective_chat.id)
              if main_menu else ReplyKeyboardRemove())
    await update.effective_message.reply_text(title, reply_markup=markup)


def issue_action_token(
        context: ContextTypes.DEFAULT_TYPE,
        storage_key: str,
) -> str:
    """Создаёт короткий одноразовый токен для опасной inline-кнопки."""
    if not hasattr(context, 'user_data') or context.user_data is None:
        context.user_data = {}
    token = secrets.token_hex(4)
    context.user_data[storage_key] = token
    return token


def consume_action_token(
        context: ContextTypes.DEFAULT_TYPE,
        storage_key: str,
        candidate: str,
) -> bool:
    """Проверяет и удаляет токен только при точном совпадении."""
    if not hasattr(context, 'user_data') or context.user_data is None:
        return False
    expected = context.user_data.get(storage_key)
    if not isinstance(expected, str) or not isinstance(candidate, str):
        return False
    if not hmac.compare_digest(expected, candidate):
        return False
    context.user_data.pop(storage_key, None)
    return True


async def ensure_user_data_loaded(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    """Гарантирует, что данные пользователя загружены из БД в context.user_data."""
    if not hasattr(context, 'user_data') or context.user_data is None:
        context.user_data = {}

    if c.UD_NAME not in context.user_data:
        # --- ИЗМЕНЕНО: Получаем доступ к БД через DI-контейнер ---
        container: Container = context.bot_data['di_container']
        db = container.db()
        session = db.get_session()
        try:
            repo = ClientRepository(session)
            client = repo.get_by_id(chat_id)
            if client:
                context.user_data[c.UD_NAME] = client.name
                if c.UD_TELEGRAM_CONTACT not in context.user_data:
                    context.user_data[c.UD_TELEGRAM_CONTACT] = client.telegram_contact
        finally:
            session.close()


def load_user_data(func_to_decorate):
    """Декоратор для автоматической загрузки данных пользователя."""

    @wraps(func_to_decorate)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        if not await require_private_chat(update):
            return None
        await ensure_user_data_loaded(update.effective_chat.id, context)
        return await func_to_decorate(update, context, *args, **kwargs)

    return wrapper


def is_valid_telegram_username(username: str) -> bool:
    """Проверяет, соответствует ли строка формату Telegram username."""
    return bool(re.match(r"^[a-zA-Z0-9_]{5,32}$", username)) and \
        not (username.startswith('_') or username.endswith('_'))
