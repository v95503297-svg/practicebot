"""Database connection facade with backward-compatible exports."""

import logging

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from .database_models import (
    BROADCAST_RECIPIENT_STATUS_INDEX,
    BROADCAST_STATUS_INDEX,
    RECURRING_BOOKING_CHAT_ID_INDEX,
    Base,
    Broadcast,
    BroadcastRecipient,
    Client,
    RecurringBooking,
    RecurringBookingNotice,
    RecurringBookingSkip,
    SentReminder,
)
from .repositories import (
    ClientRepository,
    DatabaseOperationError,
    RecurringBookingNoticeRepository,
    RecurringBookingRepository,
    RecurringBookingSkipRepository,
    SentReminderRepository,
)


__all__ = [
    "BROADCAST_RECIPIENT_STATUS_INDEX",
    "BROADCAST_STATUS_INDEX",
    "RECURRING_BOOKING_CHAT_ID_INDEX",
    "Base",
    "Broadcast",
    "BroadcastRecipient",
    "Client",
    "ClientRepository",
    "Database",
    "DatabaseOperationError",
    "RecurringBooking",
    "RecurringBookingNotice",
    "RecurringBookingNoticeRepository",
    "RecurringBookingRepository",
    "RecurringBookingSkip",
    "RecurringBookingSkipRepository",
    "SentReminder",
    "SentReminderRepository",
]

logger = logging.getLogger(__name__)


class Database:
    """Класс для управления подключением к базе данных и сессиями."""

    def __init__(self, db_url: str):
        try:
            self.engine = create_engine(db_url, hide_parameters=True)
            self.Session = sessionmaker(bind=self.engine)
            logger.info("Движок и фабрика сессий SQLAlchemy инициализированы.")
        except SQLAlchemyError as error:
            logger.critical("database_engine_failed error_type=%s", type(error).__name__)
            raise DatabaseOperationError("Не удалось настроить подключение к базе.") from None
        except Exception as error:
            logger.critical("database_engine_failed error_type=%s", type(error).__name__)
            raise

    def migrate(self) -> None:
        """Применяет все ещё не выполненные миграции схемы."""
        try:
            from .migrations import upgrade_database

            revision = upgrade_database(self.engine)
            logger.info("Схема базы данных обновлена до ревизии %s.", revision)
        except SQLAlchemyError as error:
            logger.critical("database_migration_failed error_type=%s", type(error).__name__)
            raise DatabaseOperationError("Не удалось применить миграции базы.") from None
        except Exception as error:
            logger.critical("database_migration_failed error_type=%s", type(error).__name__)
            raise

    def init_models(self) -> None:
        """Совместимый псевдоним для старого кода и тестов."""
        self.migrate()

    def get_session(self):
        """Возвращает новый экземпляр сессии."""
        return self.Session()
