"""Совместимый публичный интерфейс подсистемы рассылок.

Реализация разделена на модели состояния, хранилище, доставку и сервис
жизненного цикла. Этот модуль сохраняет прежние импорты приложения.
"""

from .broadcast_delivery import BroadcastDelivery, _retry_after_seconds
from .broadcast_models import (
    BROADCAST_CANCELLED,
    BROADCAST_COMPLETED,
    BROADCAST_PENDING,
    BROADCAST_RUNNING,
    RECIPIENT_FAILED,
    RECIPIENT_PENDING,
    RECIPIENT_SENT,
    BroadcastJob,
    BroadcastNotFoundError,
    BroadcastProgress,
    format_broadcast_progress,
)
from .broadcast_repository import BroadcastRepository
from .broadcast_service import BroadcastService

__all__ = [
    "_retry_after_seconds",
    "BROADCAST_CANCELLED",
    "BROADCAST_COMPLETED",
    "BROADCAST_PENDING",
    "BROADCAST_RUNNING",
    "RECIPIENT_FAILED",
    "RECIPIENT_PENDING",
    "RECIPIENT_SENT",
    "BroadcastDelivery",
    "BroadcastJob",
    "BroadcastNotFoundError",
    "BroadcastProgress",
    "BroadcastRepository",
    "BroadcastService",
    "format_broadcast_progress",
]
