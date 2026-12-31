"""Типы, состояния и форматирование прогресса рассылок."""

from dataclasses import dataclass

from .repositories import DatabaseOperationError


BROADCAST_PENDING = "pending"
BROADCAST_RUNNING = "running"
BROADCAST_COMPLETED = "completed"
BROADCAST_CANCELLED = "cancelled"
RECIPIENT_PENDING = "pending"
RECIPIENT_SENT = "sent"
RECIPIENT_FAILED = "failed"


class BroadcastNotFoundError(DatabaseOperationError):
    """Рассылка с указанным идентификатором отсутствует."""


@dataclass(frozen=True)
class BroadcastJob:
    id: int
    admin_chat_id: int
    message_text: str


@dataclass(frozen=True)
class BroadcastProgress:
    id: int
    status: str
    total_count: int
    sent_count: int
    failed_count: int
    pending_count: int


def format_broadcast_progress(progress: BroadcastProgress) -> str:
    status_names = {
        BROADCAST_PENDING: "ожидает запуска",
        BROADCAST_RUNNING: "выполняется",
        BROADCAST_COMPLETED: "завершена",
        BROADCAST_CANCELLED: "отменена",
    }
    return (
        f"Рассылка #{progress.id}: {status_names.get(progress.status, progress.status)}.\n"
        f"Всего: {progress.total_count}\n"
        f"Доставлено: {progress.sent_count}\n"
        f"Не доставлено: {progress.failed_count}\n"
        f"Ожидают: {progress.pending_count}"
    )
