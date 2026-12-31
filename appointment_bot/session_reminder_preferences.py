"""Shared storage for the two independent pre-session reminder intervals."""

from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from . import texts
from .database_models import Client, MeetingHistoryProfile
from .reminder_settings import FIFTEEN_MINUTES_HOURS
from .repositories import DatabaseOperationError


def read(db, chat_id):
    try:
        with db.get_session() as session:
            return session.execute(select(
                Client.reminder_hours, Client.second_reminder_hours, MeetingHistoryProfile.generation,
                Client.next_booking_hours, Client.name,
            ).outerjoin(MeetingHistoryProfile, MeetingHistoryProfile.chat_id == Client.chat_id)
              .where(Client.chat_id == chat_id)).one_or_none()
    except SQLAlchemyError:
        raise DatabaseOperationError(texts.MSG_REMINDER_DB_ERROR) from None


def set_interval(db, chat_id, hours, *, slot, expected=None):
    """Compare the selected interval and profile in the same write as the duplicate check."""
    if type(slot) is not int or slot not in (1, 2):
        raise ValueError(texts.MSG_STALE_REMINDER)
    if hours is not None and not ((type(hours) is int and 1 <= hours <= 24)
                                  or (type(hours) is float and hours == FIFTEEN_MINUTES_HOURS)):
        raise ValueError(texts.MSG_INVALID_REMINDER_HOURS)
    fields = (Client.reminder_hours, Client.second_reminder_hours)
    selected, other = fields[slot - 1], fields[2 - slot]
    statement = update(Client).where(Client.chat_id == chat_id)
    if expected is not None:
        generation, previous = expected
        owner = select(MeetingHistoryProfile.generation).where(MeetingHistoryProfile.chat_id == chat_id).scalar_subquery()
        statement = statement.where(owner == generation, selected == previous)
    if hours is not None:
        statement = statement.where(or_(other.is_(None), other != hours))
    try:
        with db.get_session() as session, session.begin():
            result = session.execute(statement.values({selected: hours}), execution_options={"synchronize_session": False})
            if result.rowcount:
                return True
            current = session.execute(select(other).where(Client.chat_id == chat_id)).one_or_none()
            if current is None:
                return False
            if hours is not None and current[0] == hours:
                raise ValueError(texts.MSG_DUPLICATE_REMINDER)
            raise ValueError("Настройка уже изменилась. Проверьте актуальное значение.")
    except SQLAlchemyError:
        raise DatabaseOperationError(texts.MSG_REMINDER_DB_ERROR) from None
