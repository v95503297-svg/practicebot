"""Local, explicit no-show exceptions. Title recognition grants no Calendar write rights."""

import datetime as dt
import hashlib
import json
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, replace

from sqlalchemy.exc import SQLAlchemyError

from . import google_calendar_gateway as calendar
from .calendar_event_types import appointment_source, event_interval
from .config import settings
from .database_models import SessionAttendance
from .google_calendar_client import CalendarServiceError
from .repositories import DatabaseOperationError


class AttendanceError(DatabaseOperationError):
    """Sanitized storage/transport failure; callers must reread, not assume success."""


class AttendanceUnavailable(ValueError):
    """No authorized, identifiable session is currently available."""


class AttendanceConflict(ValueError):
    """The Calendar occurrence or local status changed since the preview."""


@dataclass(frozen=True)
class AttendanceSnapshot:
    event_id: str
    calendar_key: str
    start: str
    end: str
    name: str
    source: str
    identity: str
    version: str | None
    no_show: bool
    can_mark: bool
    client_id: int | None = None


def _authorize(admin_id):
    if type(admin_id) is not int or not 0 < admin_id < 2**63 or admin_id not in settings.ADMIN_IDS:
        raise AttendanceUnavailable("Действие доступно только терапевту.")


def _calendar_key(value=None):
    value = settings.CALENDAR_ID if value is None else value
    if (not isinstance(value, str) or not value or len(value) > 1024
            or any(char.isspace() or not char.isprintable() for char in value)):
        raise AttendanceUnavailable("Рабочий календарь недоступен.")
    return value


def _event_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", value) is not None


def _utc(value):
    return value.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")


def _now(value):
    if isinstance(value, dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise AttendanceUnavailable("Не удалось проверить время встречи.")
        return value.astimezone(dt.timezone.utc)
    try:
        if type(value) not in (int, float):
            raise ValueError()
        return dt.datetime.fromtimestamp(value, dt.timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise AttendanceUnavailable("Не удалось проверить время встречи.") from None


def _occurrence(event, *, latest_end=None):
    if not isinstance(event, dict) or event.get("status") == "cancelled" or not _event_id(event.get("id")):
        return None
    source = appointment_source(event.get("summary"))
    if source is None:
        return None
    try:
        interval = event_interval(event.get("start"), event.get("end"))
        if interval is None:
            return None
        start, end = map(_utc, interval)
    except (ValueError, OverflowError, OSError):
        return None
    # Batch reads only need ended occurrences. Snapshots and writes omit this
    # cutoff and still bind the full identity of future/ongoing meetings.
    if latest_end is not None and end > latest_end:
        return None
    extended = event.get("extendedProperties")
    private = extended.get("private") if isinstance(extended, dict) else None
    owner = private.get("telegram_chat_id") if isinstance(private, dict) else None
    # The fingerprint is not ownership authority. It conservatively invalidates
    # a mark after an external rename/reassignment, even at the same time.
    identity = hashlib.sha256(json.dumps(
        [event["summary"], owner, source], ensure_ascii=True, sort_keys=True, default=str,
    ).encode("utf-8")).hexdigest()
    chat_id = None
    if source == "bot" and (type(owner) is int or isinstance(owner, str) and re.fullmatch(r"[0-9]{1,19}", owner)):
        parsed = int(owner)
        if 0 < parsed < 2**63:
            chat_id = parsed
    return start, end, identity, source, chat_id


def _name(summary, source):
    text = " ".join("".join(
        char if not unicodedata.category(char).startswith("C") else " " for char in summary
    ).split())
    if source == "alter":
        text = text.split(":", 1)[1].partition("(")[0].strip()
    else:
        _, opening, rest = text.partition("(")
        name, closing, _ = rest.partition(")")
        text = name.strip() if opening and closing else "Без имени"
    return (text if len(text) <= 100 else text[:99] + "…") or "Без имени"


def _matches(row, snapshot):
    return (row is not None and row.start_iso == snapshot.start and row.end_iso == snapshot.end
            and row.identity == snapshot.identity)


def _with_status(snapshot, row):
    return replace(snapshot, version=row.version if row is not None else None,
                   no_show=bool(_matches(row, snapshot) and row.no_show and snapshot.can_mark))


def _begin_write(session):
    connection = session.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


class AttendanceService:
    def __init__(self, db, clock=time.time):
        self.db, self.clock = db, clock

    async def _fresh(self, admin_id, event_id):
        _authorize(admin_id)
        if not _event_id(event_id):
            raise AttendanceUnavailable("Откройте встречу заново из расписания.")
        key = _calendar_key()
        try:
            event = await calendar.get_event(event_id)
        except CalendarServiceError:
            raise AttendanceError("Календарь временно недоступен. Откройте встречу позже.") from None
        _authorize(admin_id)
        if key != _calendar_key():
            raise AttendanceConflict("Рабочий календарь изменился. Откройте расписание заново.")
        occurrence = _occurrence(event)
        if occurrence is None or event["id"] != event_id:
            raise AttendanceUnavailable("Встреча удалена, отменена или больше не распознаётся. Откройте расписание заново.")
        start, end, identity, source, chat_id = occurrence
        snapshot = AttendanceSnapshot(event_id, key, start, end, _name(event["summary"], source), source,
                                      identity, None, False, end <= _utc(_now(self.clock())), client_id=chat_id)
        return snapshot, chat_id

    async def get_event(self, admin_id, event_id):
        snapshot, _ = await self._fresh(admin_id, event_id)
        try:
            with self.db.get_session() as session:
                return _with_status(snapshot, session.get(SessionAttendance, (snapshot.calendar_key, event_id)))
        except SQLAlchemyError:
            raise AttendanceError("Не удалось прочитать отметку. Откройте встречу позже.") from None

    async def set_no_show(self, admin_id, event_id, *, expected_version, expected_start, expected_end,
                          expected_identity, expected_calendar_key, no_show):
        _authorize(admin_id)
        if (type(no_show) is not bool or expected_version is not None and (
                not isinstance(expected_version, str) or re.fullmatch(r"[0-9a-f]{32}", expected_version) is None)):
            raise AttendanceConflict("Подтверждение устарело. Откройте встречу заново.")
        snapshot, chat_id = await self._fresh(admin_id, event_id)
        if (snapshot.calendar_key, snapshot.start, snapshot.end, snapshot.identity) != (
                expected_calendar_key, expected_start, expected_end, expected_identity):
            raise AttendanceConflict("Встреча изменилась. Откройте её заново перед отметкой.")
        if no_show and not snapshot.can_mark:
            raise AttendanceUnavailable("Отметить неявку можно только после окончания встречи.")
        try:
            with self.db.get_session() as session, session.begin():
                _begin_write(session)
                row = session.get(SessionAttendance, (snapshot.calendar_key, event_id))
                if (row.version if row is not None else None) != expected_version:
                    raise AttendanceConflict("Отметка уже изменилась. Откройте встречу заново.")
                if row is not None and not _matches(row, snapshot) and not no_show:
                    raise AttendanceConflict("Отметка относится к прежней встрече. Новая встреча не изменена.")
                current = _with_status(snapshot, row)
                if bool(_matches(row, snapshot) and row.no_show) == no_show:
                    return current
                if row is None:
                    row = SessionAttendance(calendar_key=snapshot.calendar_key, event_id=event_id)
                    session.add(row)
                row.start_iso, row.end_iso, row.identity = snapshot.start, snapshot.end, snapshot.identity
                row.chat_id, row.no_show = chat_id, int(no_show)
                row.version, row.marked_by = secrets.token_hex(16), admin_id
                row.marked_at = int(_now(self.clock()).timestamp())
                session.flush()
                result = _with_status(snapshot, row)
            return result
        except SQLAlchemyError:
            # A failure on/after commit can be ambiguous. No blind mutation retry.
            raise AttendanceError("Не удалось подтвердить сохранение. Откройте встречу и проверьте отметку.") from None


def marked_occurrences(db, events, *, now, calendar_id=None):
    """Match current raw events with saved exceptions using bounded SQLite reads."""
    key, ended = _calendar_key(calendar_id), _utc(_now(now))
    candidates, observed, conflicts = {}, {}, set()
    for event in events:
        if not isinstance(event, dict) or not _event_id(event.get("id")):
            continue
        event_id = event["id"]
        occurrence = _occurrence(event, latest_end=ended)
        value = occurrence[:3] if occurrence is not None else None
        if event_id in observed and observed[event_id] != value:
            conflicts.add(event_id)
        observed[event_id] = value
        if value is not None:
            candidates[event_id] = value
    for event_id in conflicts:
        candidates.pop(event_id, None)
    if not candidates:
        return frozenset()
    found = set()
    try:
        with db.get_session() as session:
            event_ids = list(candidates)
            for offset in range(0, len(event_ids), 400):
                rows = session.query(
                    SessionAttendance.event_id, SessionAttendance.start_iso,
                    SessionAttendance.end_iso, SessionAttendance.identity,
                ).filter(
                    SessionAttendance.calendar_key == key, SessionAttendance.no_show == 1,
                    SessionAttendance.event_id.in_(event_ids[offset:offset + 400]),
                ).all()
                found.update(row.event_id for row in rows if
                             (row.start_iso, row.end_iso, row.identity) == candidates[row.event_id])
    except SQLAlchemyError:
        raise AttendanceError("Не удалось проверить отметки неявки. Повторите загрузку позже.") from None
    return frozenset(found)
