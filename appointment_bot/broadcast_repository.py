"""Хранение рассылок и состояния доставки в базе данных."""

import datetime
from typing import Iterable

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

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
)
from .database_models import Broadcast, BroadcastRecipient
from .repositories import DatabaseOperationError


class BroadcastRepository:
    def __init__(self, session):
        self.session = session

    def create(
            self,
            admin_chat_id: int,
            message_text: str,
            chat_ids: Iterable[int],
    ) -> BroadcastProgress:
        recipients = sorted({int(chat_id) for chat_id in chat_ids})
        now = datetime.datetime.now(datetime.timezone.utc)
        broadcast = Broadcast(
            admin_chat_id=admin_chat_id,
            message_text=message_text,
            status=BROADCAST_PENDING if recipients else BROADCAST_COMPLETED,
            created_at=now,
            completed_at=None if recipients else now,
        )
        try:
            self.session.add(broadcast)
            self.session.flush()
            self.session.add_all([
                BroadcastRecipient(
                    broadcast_id=broadcast.id,
                    chat_id=chat_id,
                    status=RECIPIENT_PENDING,
                    attempts=0,
                    updated_at=now,
                )
                for chat_id in recipients
            ])
            # Commit expires ORM fields. Capture the initial result before it so
            # a later read failure cannot hide a successfully queued broadcast.
            progress = BroadcastProgress(
                id=broadcast.id,
                status=broadcast.status,
                total_count=len(recipients),
                sent_count=0,
                failed_count=0,
                pending_count=len(recipients),
            )
            self.session.commit()
            return progress
        except SQLAlchemyError:
            self.session.rollback()
            raise DatabaseOperationError("Не удалось сохранить новую рассылку.") from None

    def start(self, broadcast_id: int) -> BroadcastJob | None:
        try:
            broadcast = self.session.get(Broadcast, broadcast_id)
            if broadcast is None or broadcast.status not in {
                BROADCAST_PENDING,
                BROADCAST_RUNNING,
            }:
                return None
            broadcast.status = BROADCAST_RUNNING
            self.session.commit()
            return BroadcastJob(
                id=broadcast.id,
                admin_chat_id=broadcast.admin_chat_id,
                message_text=broadcast.message_text,
            )
        except SQLAlchemyError:
            self.session.rollback()
            raise DatabaseOperationError("Не удалось запустить рассылку.") from None

    def get_resumable_ids(self, *, after_id: int = 0, limit: int | None = None) -> list[int]:
        try:
            query = self.session.query(Broadcast.id).filter(
                Broadcast.status.in_({BROADCAST_PENDING, BROADCAST_RUNNING}), Broadcast.id > after_id,
            ).order_by(Broadcast.id)
            if limit is not None:
                query = query.limit(max(1, min(int(limit), 100)))
            rows = query.all()
            return [row[0] for row in rows]
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось найти незавершённые рассылки.") from None

    def get_pending_chat_ids(self, broadcast_id: int) -> list[int]:
        try:
            rows = self.session.query(BroadcastRecipient.chat_id).filter_by(
                broadcast_id=broadcast_id,
                status=RECIPIENT_PENDING,
            ).order_by(BroadcastRecipient.chat_id).all()
            return [row[0] for row in rows]
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось получить получателей рассылки.") from None

    def mark_recipient(
            self,
            broadcast_id: int,
            chat_id: int,
            status: str,
            attempts: int,
            last_error: str | None = None,
    ) -> bool:
        """Record surviving audience rows; privacy deletion must not recreate one."""
        try:
            updated = self.session.query(BroadcastRecipient).filter_by(
                broadcast_id=broadcast_id, chat_id=chat_id,
            ).filter(self.session.query(Broadcast.id).filter_by(id=broadcast_id).exists()).update({
                "status": status,
                "attempts": attempts,
                "last_error": last_error,
                "updated_at": datetime.datetime.now(datetime.timezone.utc),
            }, synchronize_session=False)
            if not updated and self.session.get(Broadcast, broadcast_id) is None:
                raise BroadcastNotFoundError("Рассылка не найдена.")
            self.session.commit()
            return bool(updated)
        except SQLAlchemyError:
            self.session.rollback()
            raise DatabaseOperationError("Не удалось сохранить результат доставки.") from None

    def is_cancelled(self, broadcast_id: int) -> bool:
        try:
            status = self.session.query(Broadcast.status).filter_by(
                id=broadcast_id
            ).scalar()
            return status == BROADCAST_CANCELLED
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось проверить состояние рассылки.") from None

    def complete(self, broadcast_id: int) -> BroadcastProgress:
        try:
            broadcast = self.session.get(Broadcast, broadcast_id)
            if broadcast is None:
                raise BroadcastNotFoundError("Рассылка не найдена.")
            if broadcast.status != BROADCAST_CANCELLED:
                broadcast.status = BROADCAST_COMPLETED
                broadcast.completed_at = datetime.datetime.now(datetime.timezone.utc)
                self.session.commit()
            return self.get_progress(broadcast_id)
        except SQLAlchemyError:
            self.session.rollback()
            raise DatabaseOperationError("Не удалось завершить рассылку.") from None

    def cancel(self, broadcast_id: int) -> BroadcastProgress | None:
        try:
            broadcast = self.session.get(Broadcast, broadcast_id)
            if broadcast is None:
                return None
            if broadcast.status in {BROADCAST_PENDING, BROADCAST_RUNNING}:
                broadcast.status = BROADCAST_CANCELLED
                broadcast.completed_at = datetime.datetime.now(datetime.timezone.utc)
                self.session.commit()
            return self.get_progress(broadcast_id)
        except SQLAlchemyError:
            self.session.rollback()
            raise DatabaseOperationError("Не удалось отменить рассылку.") from None

    def get_progress(self, broadcast_id: int) -> BroadcastProgress:
        try:
            broadcast = self.session.get(Broadcast, broadcast_id)
            if broadcast is None:
                raise BroadcastNotFoundError("Рассылка не найдена.")
            rows = self.session.query(
                BroadcastRecipient.status,
                func.count(BroadcastRecipient.chat_id),
            ).filter_by(broadcast_id=broadcast_id).group_by(
                BroadcastRecipient.status
            ).all()
            counts = {status: count for status, count in rows}
            return BroadcastProgress(
                id=broadcast.id,
                status=broadcast.status,
                total_count=sum(counts.values()),
                sent_count=counts.get(RECIPIENT_SENT, 0),
                failed_count=counts.get(RECIPIENT_FAILED, 0),
                pending_count=counts.get(RECIPIENT_PENDING, 0),
            )
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось прочитать состояние рассылки.") from None

    def get_latest_progress(self) -> BroadcastProgress | None:
        try:
            broadcast_id = self.session.query(func.max(Broadcast.id)).scalar()
            return self.get_progress(broadcast_id) if broadcast_id is not None else None
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось найти последнюю рассылку.") from None
