"""Persistent access control and an update guard before all conversation handlers."""

import asyncio
import logging

from sqlalchemy.exc import SQLAlchemyError
from telegram import ReplyKeyboardRemove, Update
from telegram.ext import ApplicationHandlerStop, TypeHandler

from .config import settings
from .database_models import BlockedUser, Client
from .repositories import DatabaseOperationError

logger = logging.getLogger(__name__)
BLOCKED_MESSAGE = (
    "Доступ к боту ограничен администратором. "
    "По вопросам существующих записей свяжитесь с терапевтом напрямую."
)


class AccessChangedError(DatabaseOperationError):
    """Статус доступа изменился после показа подтверждения."""


class UserAccessRepository:
    def __init__(self, session):
        self.session = session

    def is_blocked(self, chat_id: int) -> bool:
        try:
            return self.session.query(BlockedUser.chat_id).filter_by(chat_id=chat_id).first() is not None
        except SQLAlchemyError as error:
            raise DatabaseOperationError("Не удалось проверить доступ пользователя.") from error

    def blocked_ids(self, chat_ids) -> set[int]:
        try:
            return {row[0] for row in self.session.query(BlockedUser.chat_id).filter(
                BlockedUser.chat_id.in_(chat_ids),
            ).all()}
        except SQLAlchemyError as error:
            raise DatabaseOperationError("Не удалось проверить блокировки клиентов.") from error

    def page(self, page: int, size: int = 5):
        try:
            total = self.session.query(BlockedUser).count()
            page = min(max(0, page), max(0, (total - 1) // size))
            rows = self.session.query(BlockedUser.chat_id, Client.name).outerjoin(
                Client, Client.chat_id == BlockedUser.chat_id,
            ).order_by(BlockedUser.chat_id).offset(page * size).limit(size).all()
            return total, page, rows
        except SQLAlchemyError as error:
            raise DatabaseOperationError("Не удалось прочитать список блокировок.") from error

    def set_blocked(self, chat_id: int, blocked: bool, *, expected: bool, actor: int):
        if actor not in settings.ADMIN_IDS or chat_id in settings.ADMIN_IDS or not 0 < chat_id < 2**63:
            raise ValueError("Нельзя менять доступ администратора или некорректного пользователя.")
        try:
            self.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            if self.is_blocked(chat_id) != expected:
                raise AccessChangedError("Статус изменился. Откройте подтверждение заново.")
            if blocked:
                if not expected:
                    self.session.add(BlockedUser(chat_id=chat_id, blocked_by=actor))
            else:
                self.session.query(BlockedUser).filter_by(chat_id=chat_id).delete(synchronize_session=False)
            self.session.commit()
        except (DatabaseOperationError, SQLAlchemyError) as error:
            self.session.rollback()
            if isinstance(error, DatabaseOperationError):
                raise
            raise DatabaseOperationError("Не удалось изменить доступ пользователя.") from error


def build_access_handler(db):
    async def guard(update, context):
        user = update.effective_user
        if user is None or user.id in settings.ADMIN_IDS:
            return
        try:
            with db.get_session() as session:
                blocked = UserAccessRepository(session).is_blocked(user.id)
        except DatabaseOperationError:
            logger.exception("Проверка доступа недоступна; обновление отклонено.")
            message = "Не удалось проверить доступ. Попробуйте немного позже."
        else:
            if not blocked:
                return
            context.user_data.clear()
            message = BLOCKED_MESSAGE
        # Even failed Telegram delivery must not allow subsequent handlers to run.
        try:
            if update.callback_query:
                await update.callback_query.answer(message, show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(message, reply_markup=ReplyKeyboardRemove())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Access notice unavailable; action remains rejected.")
        raise ApplicationHandlerStop

    return TypeHandler(Update, guard)
