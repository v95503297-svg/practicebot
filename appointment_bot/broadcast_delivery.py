"""Доставка сообщений рассылки через Telegram с повторными попытками."""

import asyncio
import datetime
import logging
from typing import Any, Callable

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from .broadcast_models import RECIPIENT_FAILED, RECIPIENT_SENT


logger = logging.getLogger(__name__)


class BroadcastDelivery:
    def __init__(self, max_attempts: int = 3):
        self.max_attempts = max_attempts

    async def deliver(
            self,
            bot: Any,
            chat_id: int,
            message_text: str,
            *,
            can_deliver: Callable[[], bool] | None = None,
    ) -> tuple[str, int, str | None]:
        for attempt in range(1, self.max_attempts + 1):
            # Recheck after every retry sleep, before starting a new Telegram
            # request. Storage errors propagate: keep the queue recoverable.
            if can_deliver is not None and not can_deliver():
                return RECIPIENT_FAILED, attempt - 1, "recipient_unavailable"
            try:
                await bot.send_message(chat_id=chat_id, text=message_text)
                return RECIPIENT_SENT, attempt, None
            except (Forbidden, BadRequest) as e:
                logger.warning(
                    "Рассылка недоступна пользователю %s: %s",
                    chat_id,
                    type(e).__name__,
                )
                return RECIPIENT_FAILED, attempt, type(e).__name__
            except RetryAfter as e:
                if attempt == self.max_attempts:
                    return RECIPIENT_FAILED, attempt, type(e).__name__
                await asyncio.sleep(_retry_after_seconds(e) + 0.1)
            except NetworkError as e:
                if attempt == self.max_attempts:
                    return RECIPIENT_FAILED, attempt, type(e).__name__
                await asyncio.sleep(min(2 ** (attempt - 1), 30))
            except TelegramError as e:
                logger.error(
                    "Ошибка рассылки пользователю %s: %s",
                    chat_id,
                    type(e).__name__,
                )
                return RECIPIENT_FAILED, attempt, type(e).__name__
        return RECIPIENT_FAILED, self.max_attempts, "UnknownDeliveryError"

    async def send_report(
            self,
            bot: Any,
            admin_chat_id: int,
            report_text: str,
            broadcast_id: int,
    ) -> None:
        try:
            await bot.send_message(chat_id=admin_chat_id, text=report_text)
        except TelegramError as e:
            logger.error(
                "Не удалось отправить отчёт о рассылке #%s: error_type=%s",
                broadcast_id,
                type(e).__name__,
            )


def _retry_after_seconds(error: RetryAfter) -> float:
    retry_after = error.retry_after
    if isinstance(retry_after, datetime.timedelta):
        return max(0.0, retry_after.total_seconds())
    return max(0.0, float(retry_after))
