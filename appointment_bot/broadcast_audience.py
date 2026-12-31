"""Read-only audiences from explicitly owned Calendar meetings, never client names."""

import datetime as dt
import re
from dataclasses import dataclass
from typing import Iterable

from sqlalchemy.exc import SQLAlchemyError

from . import google_calendar_gateway as calendar
from .calendar_event_types import event_interval
from .config import DEFAULT_TIMEZONE, settings
from .database_models import BlockedUser, Client
from .google_calendar_client import CalendarServiceError
from .repositories import DatabaseOperationError
from .rescheduling import owned


MAX_AUDIENCE_DAYS = 31
_QUERY_CHUNK_SIZE = 400


class BroadcastAudienceRejected(ValueError):
    """Invalid input or unauthorized operation; safe to show in a private dialog."""


class BroadcastAudienceError(DatabaseOperationError):
    """The audience could not be read; never interpret this as an empty selection."""


@dataclass(frozen=True)
class BroadcastAudienceRecipient:
    chat_id: int
    name: str | None
    telegram_contact: str | None
    reminder_hours: int | float | None
    second_reminder_hours: int | float | None = None


@dataclass(frozen=True)
class BroadcastAudienceSnapshot:
    from_on: dt.date
    through_on: dt.date
    recipients: tuple[BroadcastAudienceRecipient, ...]

    @property
    def recipient_ids(self) -> tuple[int, ...]:
        return tuple(recipient.chat_id for recipient in self.recipients)


def authorize(admin_id):
    if type(admin_id) is not int or not 0 < admin_id < 2**63 or admin_id not in settings.ADMIN_IDS:
        raise BroadcastAudienceRejected("Рассылка доступна только администратору.")


def normalize_recipient_ids(recipient_ids: Iterable[int]) -> tuple[int, ...]:
    """Explicit empty input stays empty; reject coercions of unrelated identifiers."""
    try:
        values = tuple(recipient_ids)
    except TypeError:
        raise BroadcastAudienceRejected("Не удалось проверить получателей рассылки.") from None
    if any(type(value) is not int or not 0 < value < 2**63 for value in values):
        raise BroadcastAudienceRejected("Не удалось проверить получателей рассылки.")
    return tuple(sorted(set(values)))


def select_recipients(session, recipient_ids: tuple[int, ...]) -> tuple[BroadcastAudienceRecipient, ...]:
    """Read current profiles and blocks in bounded batches, without loading all clients."""
    result = []
    try:
        for offset in range(0, len(recipient_ids), _QUERY_CHUNK_SIZE):
            rows = session.query(
                Client.chat_id, Client.name, Client.telegram_contact, Client.reminder_hours,
                Client.second_reminder_hours,
            ).filter(
                Client.chat_id.in_(recipient_ids[offset:offset + _QUERY_CHUNK_SIZE]),
                ~Client.chat_id.in_(session.query(BlockedUser.chat_id)),
            ).order_by(Client.chat_id).all()
            result.extend(BroadcastAudienceRecipient(*row) for row in rows)
    except SQLAlchemyError:
        raise BroadcastAudienceError("Не удалось проверить получателей рассылки.") from None
    return tuple(result)


def _bounds(from_on, through_on):
    if (type(from_on) is not dt.date or type(through_on) is not dt.date
            or through_on < from_on or through_on == dt.date.max
            or (through_on - from_on).days >= MAX_AUDIENCE_DAYS):
        raise BroadcastAudienceRejected("Выберите день или период не более 31 дня включительно.")
    try:
        first = DEFAULT_TIMEZONE.localize(dt.datetime.combine(from_on, dt.time.min))
        last = DEFAULT_TIMEZONE.localize(dt.datetime.combine(through_on + dt.timedelta(days=1), dt.time.min))
        return first, last
    except (ValueError, OverflowError):
        raise BroadcastAudienceRejected("Не удалось проверить выбранные даты.") from None


def _occurrence(event, first, last):
    extended = event.get("extendedProperties")
    private = extended.get("private") if isinstance(extended, dict) else None
    raw_id = private.get("telegram_chat_id") if isinstance(private, dict) else None
    if not isinstance(raw_id, str) or re.fullmatch(r"[1-9][0-9]{0,18}", raw_id) is None:
        return None
    chat_id = int(raw_id)
    if chat_id >= 2**63 or not owned(event, chat_id):
        return None
    try:
        interval = event_interval(event.get("start"), event.get("end"))
        if interval is not None and first <= interval[0] < last:
            return chat_id, *interval
    except (ValueError, OverflowError, OSError):
        pass
    return None


class BroadcastAudienceService:
    def __init__(self, db):
        self.db = db

    authorize = staticmethod(authorize)

    async def preview(self, admin_id: int, from_on: dt.date, through_on: dt.date) -> BroadcastAudienceSnapshot:
        authorize(admin_id)
        first, last = _bounds(from_on, through_on)
        try:
            events = await calendar.list_events({
                "timeMin": first.isoformat(), "timeMax": last.isoformat(),
                "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
                "fields": "nextPageToken,items(id,status,summary,start,end,extendedProperties)",
            }, operation="получение получателей адресной рассылки")
        except CalendarServiceError:
            raise BroadcastAudienceError("Не удалось прочитать записи из календаря. Попробуйте позже.") from None
        authorize(admin_id)
        if not isinstance(events, list):
            raise BroadcastAudienceError("Не удалось прочитать записи из календаря. Попробуйте позже.")
        occurrences = {}
        for event in events:
            if not isinstance(event, dict):
                continue
            event_id = event.get("id")
            if not isinstance(event_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", event_id) is None:
                continue
            occurrence = _occurrence(event, first, last)
            # A repeated resource with conflicting owner/interval/status is not
            # a reliable reason to contact either client. Identical copies dedupe.
            if event_id in occurrences and occurrences[event_id] != occurrence:
                occurrences[event_id] = None
            else:
                occurrences[event_id] = occurrence
        recipient_ids = tuple(sorted({value[0] for value in occurrences.values() if value is not None}))
        try:
            with self.db.get_session() as session:
                recipients = select_recipients(session, recipient_ids)
        except SQLAlchemyError:
            raise BroadcastAudienceError("Не удалось проверить получателей рассылки.") from None
        return BroadcastAudienceSnapshot(from_on, through_on, recipients)
