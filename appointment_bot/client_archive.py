"""Versioned organizational archive; never mutate appointments or client access."""

import datetime as dt
import re
import secrets
import time
from dataclasses import dataclass

from sqlalchemy.exc import SQLAlchemyError

from . import google_calendar_gateway as calendar
from .calendar_event_types import appointment_source, event_interval
from .config import DEFAULT_TIMEZONE, settings
from .database_models import Client, ClientArchive, RecurringBooking
from .google_calendar_client import CalendarServiceError
from .repositories import DatabaseOperationError


WINDOW_DAYS = 365


def restore_after_booking(session, client_id, *, actor_id=None):
    """Internal hook in a newly confirmed booking transaction, never on replay."""
    row = session.get(ClientArchive, client_id)
    if row is not None and row.archived == 1:
        row.archived, row.version = 0, secrets.token_hex(16)
        row.updated_at = int(time.time())
        row.updated_by = actor_id if type(actor_id) is int and 0 < actor_id < 2**63 else client_id


class ArchiveRejected(ValueError):
    """A safe refusal: refresh the administrative archive action before retrying."""


@dataclass(frozen=True)
class ArchiveSnapshot:
    client_id: int
    name: str
    archived: bool
    version: str
    profile: tuple
    rule: tuple | None


@dataclass(frozen=True)
class ArchiveMeeting:
    event_id: str
    start: dt.datetime
    end: dt.datetime


@dataclass(frozen=True)
class ArchivePreview:
    snapshot: ArchiveSnapshot
    meetings: tuple[ArchiveMeeting, ...]
    window_days: int = WINDOW_DAYS


def _authorize(admin_id, client_id):
    if type(admin_id) is not int or admin_id not in settings.ADMIN_IDS or not 0 < admin_id < 2**63:
        raise ArchiveRejected("Архив клиентов доступен только администратору.")
    if type(client_id) is not int or not 0 < client_id < 2**63:
        raise ArchiveRejected("Выберите действующего клиента из базы.")


def _begin_write(session):
    connection = session.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _snapshot(session, admin_id, client_id, *, prepare=False):
    client = session.get(Client, client_id)
    if client is None:
        raise ArchiveRejected("Клиент удалён. Откройте клиентскую базу заново.")
    rule = session.query(RecurringBooking).filter_by(chat_id=client_id).first()
    row = session.get(ClientArchive, client_id)
    if row is None:
        if not prepare:
            raise ArchiveRejected("Данные клиента изменились. Откройте архивное действие заново.")
        # Preparing an action materializes only its empty concurrency marker.
        # Explicit deletion also removes it, invalidating old profile previews.
        row = ClientArchive(chat_id=client_id, archived=0, version=secrets.token_hex(16),
                            updated_at=int(time.time()), updated_by=admin_id)
        session.add(row)
        session.flush()
    if row.archived not in (0, 1) or not isinstance(row.version, str) or re.fullmatch(r"[0-9a-f]{32}", row.version) is None:
        raise ArchiveRejected("Состояние архива требует проверки. Откройте клиентскую базу заново.")
    profile = tuple(getattr(client, field) for field in (
        "chat_id", "name", "telegram_contact", "reminder_hours", "second_reminder_hours", "timezone_name",
    ))
    rule_data = tuple(getattr(rule, field) for field in (
        "id", "day_of_week", "time", "interval_weeks", "anchor_date", "second_day_of_week", "second_time",
    )) if rule is not None else None
    return ArchiveSnapshot(client_id, client.name, bool(row.archived), row.version, profile, rule_data)


def _owned(event, client_id):
    extended = event.get("extendedProperties")
    private = extended.get("private") if isinstance(extended, dict) else None
    # A title or matching name alone never establishes ownership.
    return (appointment_source(event.get("summary")) == "bot" and isinstance(private, dict)
            and private.get("telegram_chat_id") == str(client_id))


def _meeting(event, client_id, first, last):
    if event.get("status") == "cancelled" or not _owned(event, client_id):
        return None
    try:
        interval = event_interval(event.get("start"), event.get("end"))
        if interval is None:
            raise CalendarServiceError("Не удалось проверить время клиентской встречи. Попробуйте позже.")
        if first < interval[0] < last:
            return ArchiveMeeting(event["id"], *interval)
    except (ValueError, OverflowError, OSError):
        raise CalendarServiceError("Не удалось проверить время клиентской встречи. Попробуйте позже.") from None
    return None


class ClientArchiveService:
    def __init__(self, db):
        self.db = db

    def snapshot(self, admin_id: int, client_id: int) -> ArchiveSnapshot:
        """Prepare a versioned action snapshot, not a read-only card/list lookup."""
        _authorize(admin_id, client_id)
        try:
            with self.db.get_session() as session, session.begin():
                _begin_write(session)
                return _snapshot(session, admin_id, client_id, prepare=True)
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось проверить архив клиента. Попробуйте позже.") from None

    async def preview(self, admin_id: int, client_id: int) -> ArchivePreview:
        before = self.snapshot(admin_id, client_id)
        first = dt.datetime.now(DEFAULT_TIMEZONE)
        last = first + dt.timedelta(days=WINDOW_DAYS)
        calendar_id = settings.CALENDAR_ID
        try:
            events = await calendar.list_events({
                "timeMin": first.isoformat(), "timeMax": last.isoformat(),
                "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
                "privateExtendedProperty": f"telegram_chat_id={client_id}",
                "fields": "nextPageToken,items(id,status,summary,start,end,extendedProperties)",
            }, operation="проверка встреч перед архивированием клиента")
        except CalendarServiceError:
            raise CalendarServiceError("Не удалось проверить будущие встречи. Попробуйте позже.") from None
        if not isinstance(events, list):
            raise CalendarServiceError("Не удалось проверить будущие встречи. Попробуйте позже.")
        _authorize(admin_id, client_id)
        if calendar_id != settings.CALENDAR_ID:
            raise ArchiveRejected("Календарь изменился. Проверьте архивное действие заново.")
        try:
            with self.db.get_session() as session, session.begin():
                _begin_write(session)
                # Do not recreate an action marker removed during Calendar I/O.
                after = _snapshot(session, admin_id, client_id)
                if before != after:
                    raise ArchiveRejected("Данные клиента изменились. Проверьте архивное действие заново.")
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось проверить архив клиента. Попробуйте позже.") from None
        occurrences = {}
        for event in events:
            if not isinstance(event, dict):
                raise CalendarServiceError("Не удалось проверить будущие встречи. Попробуйте позже.")
            event_id = event.get("id")
            if not isinstance(event_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", event_id) is None:
                if _owned(event, client_id) and event.get("status") != "cancelled":
                    raise CalendarServiceError("Не удалось проверить клиентскую встречу. Попробуйте позже.")
                continue
            meeting = _meeting(event, client_id, first, last)
            if event_id in occurrences and occurrences[event_id] != meeting:
                raise CalendarServiceError("Данные клиентских встреч противоречат друг другу. Попробуйте позже.")
            occurrences[event_id] = meeting
        meetings = tuple(sorted((value for value in occurrences.values() if value is not None),
                                key=lambda value: (value.start, value.end, value.event_id)))
        return ArchivePreview(after, meetings)

    def set_archived(self, admin_id: int, expected: ArchiveSnapshot, archived: bool) -> ArchiveSnapshot:
        if type(expected) is not ArchiveSnapshot or type(archived) is not bool:
            raise ArchiveRejected("Откройте архивное действие заново.")
        _authorize(admin_id, expected.client_id)
        try:
            with self.db.get_session() as session, session.begin():
                _begin_write(session)
                current = _snapshot(session, admin_id, expected.client_id)
                if current != expected:
                    raise ArchiveRejected("Данные клиента изменились. Откройте архивное действие заново.")
                if current.archived == archived:
                    raise ArchiveRejected("Клиент уже в выбранном списке. Откройте клиентскую базу заново.")
                row = session.get(ClientArchive, expected.client_id)
                row.archived = int(archived)
                row.version = secrets.token_hex(16)
                row.updated_at, row.updated_by = int(time.time()), admin_id
                session.flush()
                return _snapshot(session, admin_id, expected.client_id)
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось сохранить архив клиента. Проверьте его состояние перед повтором.") from None
