"""Persist transfer notices with the journal; deliver independently of Calendar."""

import logging

from telegram.error import TelegramError

from .bot_keyboards import main_menu_keyboard
from .booking_presentation import booking_timezone_label
from .config import settings
from .notifications import acknowledge_confirmation

logger = logging.getLogger(__name__)


def _client_text(result):
    # Durable results contain scheduling-zone clock values, not the client's
    # display preference. Keep that source explicit, including recovery delivery.
    if result.status == "success":
        return result.message + "\n\n" + booking_timezone_label()
    return result.message


def _admin_text(chat_id, result):
    text = (f"{'↪️ Перенос встречи' if result.status == 'success' else '⚠️ Проверьте незавершённый перенос'}"
            f"\n{result.client_label}\nID клиента: {chat_id}\nБыло: {result.old}\nНовое время: {result.new}")
    if result.status == "review":
        text += "\nСобытия изменились извне. Не удаляйте журнал переноса до проверки обеих записей."
    return text


def enqueue_reschedule(notifications, chat_id, result, *, session=None):
    if not result.notification_key:
        raise ValueError("Missing persistent reschedule notification key")
    keys = [(f"{result.notification_key}:client", chat_id, _client_text(result), main_menu_keyboard(chat_id))]
    if result.status in ("success", "review") and settings.NOTIFY_USER_ID:
        keys.append((f"{result.notification_key}:admin", settings.NOTIFY_USER_ID,
                     _admin_text(chat_id, result), None))
    for key, recipient, text, markup in keys:
        notifications.enqueue(key, recipient, text, subject_id=chat_id,
                              session=session, reply_markup=markup)
    return [key for key, *_ in keys]


async def notify_reschedule(bot, chat_id, result, *, include_client=False, notifications=None):
    if notifications is not None and result.notification_key:
        keys = enqueue_reschedule(notifications, chat_id, result)
        if not include_client:
            # Only used after a successful Telegram confirmation edit.
            acknowledge_confirmation(notifications, keys[0])
            keys = keys[1:]
        for key in keys:
            await notifications.deliver(bot, key=key)
        return True  # Persisted, not a promise of immediate Telegram delivery.
    delivered = True
    if include_client:
        try:
            await bot.send_message(chat_id, _client_text(result), reply_markup=main_menu_keyboard(chat_id))
        except TelegramError:
            logger.warning("Could not deliver reschedule result to client.")
            # A blocked Telegram chat must not cause repeated alerts to the therapist.
    if result.status in ("success", "review") and settings.NOTIFY_USER_ID:
        try:
            await bot.send_message(settings.NOTIFY_USER_ID, _admin_text(chat_id, result))
        except TelegramError:
            logger.warning("Could not deliver reschedule result to therapist.")
            delivered = False
    return delivered
