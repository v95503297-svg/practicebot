"""Limits on new self-service writes, independent of Telegram navigation and recovery."""
import time

from .database_models import BlockedUser, MeetingHistoryChange

MAX_CHANGES_PER_HOUR = 6
FIRST_SESSION_REQUIRED = (
    "Регулярная запись откроется после первой встречи. "
    "Пока выберите «Обычная запись» в разделе «Записаться»."
)


class BookingRestricted(ValueError):
    """Safe explanation to display to the client before any Calendar mutation."""


def check_client_changes(session, chat_id):
    if session.get(BlockedUser, chat_id) is not None:
        raise BookingRestricted("Запись недоступна.")
    # Applied changes survive a cancellation and a process restart. A failed
    # attempt, viewing slots or cancelling must never consume this allowance.
    exhausted = session.query(MeetingHistoryChange.operation_id).filter(
        MeetingHistoryChange.chat_id == chat_id, MeetingHistoryChange.actor == "client",
        MeetingHistoryChange.action.in_(("booked", "rescheduled")),
        MeetingHistoryChange.phase == "applied", MeetingHistoryChange.confirmed_at > int(time.time()) - 3600,
    ).offset(MAX_CHANGES_PER_HOUR - 1).first()
    if exhausted:
        raise BookingRestricted(
            f"За час можно сделать до {MAX_CHANGES_PER_HOUR} записей и переносов. Попробуйте позже. "
            "Отменить встречу можно в «Моих записях»."
        )
