"""Private, opt-in feedback: preview, one-use confirmation, no durable message store."""

import hmac
import logging
import math
import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import bot_keyboards, texts, therapist_profile
from ..config import settings
from . import common_utils
from .constants import UD_FEEDBACK, UD_FEEDBACK_COOLDOWN
from .states import State

logger = logging.getLogger(__name__)
MAX_TEXT_UNITS = 2000
DRAFT_TTL = 15 * 60
COOLDOWN = 60
EXPIRED = (
    f"Эта кнопка устарела. Откройте «{texts.CONTACT_MENU_TITLE} → Контакты → Сообщение терапевту» "
    "или /feedback заново."
)
UNAVAILABLE = "Обратная связь через бота сейчас недоступна. Пожалуйста, свяжитесь с терапевтом напрямую."
UNCERTAIN = (
    "Не удалось подтвердить доставку. Сообщение могло прийти — бот не будет отправлять его повторно. "
    f"При необходимости свяжитесь с терапевтом напрямую через «{texts.CONTACT_MENU_TITLE} → Контакты»."
)


def entry_handlers():
    return [
        CommandHandler('feedback', start_feedback),
        MessageHandler(filters.Text([texts.FEEDBACK_TEXT, texts.LEGACY_FEEDBACK_TEXT]), start_feedback),
        MessageHandler(filters.Text([
            texts.CONTACT_DETAILS_TEXT, texts.LEGACY_CONTACT_MENU_TEXT, texts.BOT_CONTACT_BUTTON_TEXT_FINAL,
        ]), show_contact_menu),
        # Old feedback buttons get an accurate expiry response, including after restart.
        CallbackQueryHandler(confirm_feedback, pattern=r'^feedback:'),
    ]


def state_handlers():
    return {
        State.CONTACT_MENU: [MessageHandler(filters.ALL & ~filters.COMMAND, contact_choice)],
        State.FEEDBACK_INPUT: [MessageHandler(filters.ALL & ~filters.COMMAND, receive_feedback)],
        State.FEEDBACK_CONFIRM: [
            MessageHandler(filters.ALL & ~filters.COMMAND, receive_feedback),
        ],
    }


async def _private(update):
    user, chat = update.effective_user, update.effective_chat
    if user and chat and chat.type == 'private' and chat.id == user.id and user.id > 0:
        return True
    message = "Обратная связь доступна только в личном чате с ботом: /feedback."
    if update.callback_query:
        await update.callback_query.answer(message, show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text(message)
    return False


def _recipient():
    # Do not silently send private feedback to a non-admin notification chat.
    target = settings.NOTIFY_USER_ID
    return target if target > 0 and target in settings.ADMIN_IDS else None


def _waiting(context):
    return max(0, math.ceil(context.user_data.get(UD_FEEDBACK_COOLDOWN, 0) - time.monotonic()))


def _new_draft(update, context):
    context.user_data[UD_FEEDBACK] = {
        'sender': update.effective_user.id, 'expires': time.monotonic() + DRAFT_TTL,
        'phase': 'input',
    }


def _draft(update, context):
    draft = context.user_data.get(UD_FEEDBACK)
    if (isinstance(draft, dict) and draft.get('sender') == update.effective_user.id
            and draft.get('expires', 0) > time.monotonic()):
        return draft
    return None


async def show_contact_menu(update, context):
    if not await _private(update):
        return None
    common_utils.clear_user_conversation_data(context)
    await update.effective_message.reply_text(
        texts.BOT_CONTACT_MESSAGE_FINAL
        + (f"\n\n📢 Telegram-канал: {therapist_profile.TELEGRAM_CHANNEL_URL}" if therapist_profile.TELEGRAM_CHANNEL_URL else "")
        + "\n\nМожно написать напрямую или оставить сообщение через бота.",
        parse_mode=None, disable_web_page_preview=True,
        reply_markup=ReplyKeyboardMarkup([[texts.FEEDBACK_TEXT], [texts.BACK_BUTTON_TEXT]], resize_keyboard=True),
    )
    return State.CONTACT_MENU


async def contact_choice(update, context):
    if not await _private(update):
        return None
    if update.message and update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        from .therapist_handlers import show_therapist_contact_menu
        return await show_therapist_contact_menu(update, context)
    return await show_contact_menu(update, context)


async def start_feedback(update, context):
    if not await _private(update):
        return None
    common_utils.clear_user_conversation_data(context)
    if _recipient() is None:
        return await common_utils.show_main_menu(update, context, UNAVAILABLE)
    if seconds := _waiting(context):
        return await common_utils.show_main_menu(update, context, f"Следующее сообщение можно отправить через {seconds} сек.")
    _new_draft(update, context)
    await update.effective_message.reply_text(
        f"{texts.FEEDBACK_TEXT}\n\n"
        f"Получатель: {settings.BOT_CONTACT_NAME}. Сообщение не анонимное: "
        "имя, Telegram ID и контакт будут видны, сообщение останется у терапевта.\n\n"
        "Пришлите только текст, до 2000 знаков (эмодзи могут считаться за два). Далее — предпросмотр.",
        parse_mode=None, reply_markup=bot_keyboards.back_keyboard(),
    )
    return State.FEEDBACK_INPUT


def _envelope(user, text):
    name = ' '.join(user.full_name.split())[:100]
    contact = '@' + user.username if user.username else 'username не указан'
    return (f"✉️ Обратная связь от клиента\nОт: {name}\n"
            f"Telegram ID: {user.id}\nКонтакт: {contact}\n\nСообщение:\n{text}")


async def receive_feedback(update, context):
    if not await _private(update):
        return None
    message = update.message
    if not message:  # Edited messages do not change a previously confirmed draft.
        return None
    if message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await show_contact_menu(update, context)
    draft = _draft(update, context)
    if draft is None:
        return await common_utils.show_main_menu(update, context, EXPIRED)
    text = (message.text or '').strip()
    if not text or len(text.encode('utf-16-le')) // 2 > MAX_TEXT_UNITS:
        await message.reply_text("Пришлите непустой текст до 2000 знаков одним сообщением, без вложений.")
        return State.FEEDBACK_CONFIRM if draft['phase'] == 'confirm' else State.FEEDBACK_INPUT
    body = _envelope(update.effective_user, text)
    token = secrets.token_hex(4)
    draft.update(phase='confirm', body=body, token=token, recipient=_recipient())
    try:
        await message.reply_text(
            "Проверьте сообщение перед отправкой:\n\n" + body + "\n\nОтправить терапевту?",
            parse_mode=None, protect_content=True, disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton('📨 Отправить', callback_data=f'feedback:send:{token}')],
                [InlineKeyboardButton('✏️ Изменить', callback_data=f'feedback:edit:{token}'),
                 InlineKeyboardButton('❌ Не отправлять', callback_data=f'feedback:cancel:{token}')],
            ]),
        )
    except TelegramError:
        logger.warning('Не удалось показать предпросмотр обратной связи.')
        return await common_utils.show_main_menu(
            update, context, 'Не удалось показать предпросмотр. Терапевту ничего не отправлено. Попробуйте /feedback заново.',
        )
    return State.FEEDBACK_CONFIRM


async def _answer(query, text=None):
    try:
        await query.answer(text, show_alert=bool(text))
    except TelegramError:
        logger.debug('Не удалось подтвердить callback обратной связи.')


async def _close_preview(query):
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        logger.debug('Не удалось убрать устаревшие кнопки обратной связи.')


async def confirm_feedback(update, context):
    if not await _private(update):
        return None
    query = update.callback_query
    if not query:
        return None
    draft = _draft(update, context)
    match = re.fullmatch(r'feedback:(send|edit|cancel):([a-f0-9]{8})', query.data) if isinstance(query.data, str) else None
    valid = (draft is not None and draft.get('phase') == 'confirm' and match is not None
             and hmac.compare_digest(draft.get('token', ''), match[2]))
    if not valid:
        await _answer(query, EXPIRED)
        if draft:
            return State.FEEDBACK_CONFIRM if draft['phase'] == 'confirm' else State.FEEDBACK_INPUT
        return await common_utils.show_main_menu(update, context, EXPIRED)
    # Consume before the first await: a duplicated/parallel callback cannot send twice.
    context.user_data.pop(UD_FEEDBACK, None)
    action = match[1]
    if action == 'send':
        recipient = _recipient()
        if recipient is None or recipient != draft['recipient']:
            result = UNAVAILABLE
        elif seconds := _waiting(context):
            result = f"Следующее сообщение можно отправить через {seconds} сек."
        else:
            context.user_data[UD_FEEDBACK_COOLDOWN] = time.monotonic() + COOLDOWN
            await _answer(query)
            try:
                await context.bot.send_message(
                    chat_id=recipient, text=draft['body'], parse_mode=None,
                    protect_content=True, disable_web_page_preview=True,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                        'Открыть Telegram-профиль', url=f'tg://user?id={update.effective_user.id}',
                    )]]),
                )
            except TelegramError:
                # Never log the body/exception or retry an ambiguous Telegram write.
                logger.warning('Доставка обратной связи не подтверждена; автоматического повтора нет.')
                result = UNCERTAIN
            else:
                result = 'Спасибо! Сообщение отправлено терапевту.'
            await _close_preview(query)
            return await common_utils.show_main_menu(update, context, result)
    else:
        result = 'Сообщение не отправлено.'
    await _answer(query)
    await _close_preview(query)
    if action == 'edit':
        _new_draft(update, context)
        await update.effective_message.reply_text(
            'Пришлите исправленный текст целиком. Ничего ещё не отправлено.',
            reply_markup=bot_keyboards.back_keyboard(),
        )
        return State.FEEDBACK_INPUT
    return await common_utils.show_main_menu(update, context, result)
