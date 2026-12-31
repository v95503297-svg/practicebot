"""Private organizational history, never authority to mutate Google Calendar.

Every Calendar write first persists a minimal intent. Confirming it is idempotent;
an unavailable database never becomes an empty history or a Calendar retry.
"""

import asyncio
import datetime as dt
import hashlib
import json
import logging
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import and_, exists, func, or_
from sqlalchemy.exc import SQLAlchemyError

from . import google_calendar_gateway as calendar
from .attendance import _occurrence
from .calendar_event_types import appointment_source
from .client_statistics import MOSCOW, _interval, _owner
from .config import settings
from .database_models import (
    AppointmentActivity, Client, MeetingHistoryChange, MeetingHistoryProfile,
    MeetingRecord, SessionAttendance,
)
from .google_calendar_client import CalendarServiceError
from .repositories import DatabaseOperationError, has_pending_booking_operation

logger = logging.getLogger(__name__)
MARKER = "meeting_history_operation"
_UNAVAILABLE = "История встреч временно недоступна. Попробуйте позже."
_ACTIONS = {"booked", "cancelled", "rescheduled"}
_ACTORS = {"client", "therapist", "system", "unknown"}


class HistoryUnavailable(DatabaseOperationError):
    """Storage or source unavailable; never replace with an empty success."""


class HistoryConflict(ValueError):
    """A stale, foreign or contradictory operation cannot rewrite history."""


@dataclass(frozen=True)
class Meeting:
    meeting_id: str
    event_id: str
    start: dt.datetime
    end: dt.datetime | None
    status: str
    recurring: bool
    moved: bool
    actor: str
    reason: str | None


@dataclass(frozen=True)
class Change:
    action: str
    created_at: dt.datetime
    actor: str
    old_start: dt.datetime | None
    new_start: dt.datetime | None
    reason: str | None


@dataclass(frozen=True)
class MeetingDetail:
    meeting: Meeting
    changes: tuple[Change, ...]
    truncated: bool = False


@dataclass(frozen=True)
class MeetingPage:
    items: tuple[Meeting, ...]
    has_more: bool
    first_date: dt.date | None
    last_date: dt.date


@dataclass(frozen=True)
class RefreshResult:
    imported: int
    skipped: int
    incomplete: bool
    as_of: dt.datetime


def _now(value=None):
    value = dt.datetime.now(dt.timezone.utc) if value is None else value
    if not isinstance(value, dt.datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise HistoryConflict("Не удалось определить время встречи.")
    return value.astimezone(dt.timezone.utc)


def _iso(value):
    return _now(value).isoformat(timespec="microseconds")


def _date(value):
    if value is None:
        return None
    try:
        return _now(dt.datetime.fromisoformat(value))
    except (ValueError, TypeError):
        raise HistoryUnavailable(_UNAVAILABLE) from None


def _chat(chat_id):
    if type(chat_id) is not int or not 0 < chat_id < 2**63:
        raise HistoryConflict("Профиль клиента недоступен.")
    return chat_id


def _key():
    key = settings.CALENDAR_ID
    if not isinstance(key, str) or not key or len(key) > 1024:
        raise HistoryUnavailable(_UNAVAILABLE)
    return key


def _private(event):
    value = event.get("extendedProperties") if isinstance(event, dict) else None
    return value.get("private", {}) if isinstance(value, dict) and isinstance(value.get("private", {}), dict) else {}


def _snapshot(event, chat_id, *, owned=True):
    if not isinstance(event, dict) or event.get("status") == "cancelled":
        raise HistoryConflict("Данные встречи изменились.")
    event_id, interval = event.get("id"), _interval(event)
    if not isinstance(event_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,2048}", event_id) is None or interval is None:
        raise HistoryConflict("Не удалось определить встречу.")
    if owned and _owner(event) != chat_id:
        raise HistoryConflict("Встреча не принадлежит клиенту.")
    occurrence = _occurrence(event)
    private = _private(event)
    return {
        "event_id": event_id, "start": _iso(interval[0]), "end": _iso(interval[1]),
        "identity": occurrence[2] if occurrence is not None and owned else None,
        "recurring": bool(private.get("recurring_subscription_id") or private.get("recurring_rule_id")
                          or private.get("booking_origin") == "recurring"),
        "etag": event.get("etag") if isinstance(event.get("etag"), str) and len(event["etag"]) <= 1024 else None,
    }


def _payload(change):
    try:
        data = json.loads(change.payload)
        if not isinstance(data, dict) or set(data) != {"calendar", "before", "after"}:
            raise ValueError()
        if not isinstance(data["calendar"], str) or not data["calendar"]:
            raise ValueError()
        for value in (data["before"], data["after"]):
            if value is None:
                continue
            if not isinstance(value, dict) or set(value) != {"event_id", "start", "end", "identity", "recurring", "etag"}:
                raise ValueError()
            if not isinstance(value["event_id"], str) or not value["event_id"]:
                raise ValueError()
            if _date(value["start"]) >= _date(value["end"]):
                raise ValueError()
        if change.action not in _ACTIONS or change.actor not in _ACTORS:
            raise ValueError()
        if change.action != "booked" and data["before"] is None or change.action != "cancelled" and data["after"] is None:
            raise ValueError()
        return data
    except (ValueError, TypeError, KeyError):
        raise HistoryUnavailable(_UNAVAILABLE) from None


@contextmanager
def _transaction(db, session=None):
    try:
        if session is not None:
            yield session
        else:
            with db.get_session() as current, current.begin():
                connection = current.connection()
                if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                yield current
    except SQLAlchemyError:
        raise HistoryUnavailable(_UNAVAILABLE) from None


def _require_profile(session, chat_id):
    if session.get(Client, _chat(chat_id)) is None:
        raise HistoryUnavailable("Профиль клиента больше недоступен.")


def ensure_profile(session, chat_id, *, now=None, legacy_import_allowed=False):
    """Called in the profile creation transaction; deletion removes this epoch."""
    _require_profile(session, chat_id)
    row = session.get(MeetingHistoryProfile, chat_id)
    if row is None:
        row = MeetingHistoryProfile(chat_id=chat_id, legacy_import_allowed=int(legacy_import_allowed),
                                    created_at=int(_now(now).timestamp()), generation=secrets.token_hex(16))
        session.add(row)
        session.flush()
    return row


def _find(session, chat_id, key, snapshot):
    return session.query(MeetingRecord).filter(
        MeetingRecord.chat_id == chat_id, MeetingRecord.calendar_key == key,
        MeetingRecord.event_id == snapshot["event_id"], MeetingRecord.start_iso == snapshot["start"],
        MeetingRecord.state.in_(("scheduled", "uncertain")),
    ).order_by(MeetingRecord.created_at.desc(), MeetingRecord.meeting_id).first()


def _touch(session, chat_id):
    session.query(MeetingHistoryProfile).filter_by(chat_id=chat_id).update(
        {MeetingHistoryProfile.revision: MeetingHistoryProfile.revision + 1})


def _new(session, chat_id, key, snapshot, *, state, source, actor, timestamp):
    row = MeetingRecord(meeting_id=secrets.token_hex(16), chat_id=chat_id, calendar_key=key,
                        event_id=snapshot["event_id"], start_iso=snapshot["start"], end_iso=snapshot["end"],
                        identity=snapshot["identity"], recurring=int(snapshot["recurring"]), state=state,
                        source=source, actor=actor, reason=None, created_at=timestamp, updated_at=timestamp)
    session.add(row)
    session.flush()
    return row


def _standalone_root(operation_id):
    """Standalone attempts share a precondition, not mutable actor/reason data."""
    if isinstance(operation_id, str) and re.fullmatch(r"[0-9a-f]{64}(?::[0-9a-f]{32})?", operation_id):
        return operation_id[:64]
    return None


def _attempt_family(root):
    return or_(MeetingHistoryChange.operation_id == root,
               MeetingHistoryChange.operation_id.like(root + ":%"))


def _precondition(data, action):
    source = data["before"] if action == "cancelled" else data["after"]
    return data["calendar"], *(source[field] for field in ("event_id", "etag", "start", "end"))


def _finish(session, change):
    if change.phase == "applied":
        return change.meeting_id
    if change.phase != "pending":
        raise HistoryConflict("Операция уже завершена иначе.")
    _require_profile(session, change.chat_id)
    data = _payload(change)
    row = session.get(MeetingRecord, change.meeting_id)
    if row is None or row.chat_id != change.chat_id or row.calendar_key != data["calendar"]:
        raise HistoryConflict("История встречи изменилась.")
    if change.action != "booked":
        previous = data["before"]
        if (row.event_id, row.start_iso, row.end_iso) != (previous["event_id"], previous["start"], previous["end"]):
            raise HistoryConflict("Встреча уже перенесена другой операцией.")
    target = data["before"] if change.action == "cancelled" else data["after"]
    row.event_id, row.start_iso, row.end_iso = target["event_id"], target["start"], target["end"]
    row.identity = target["identity"]
    row.recurring = int(bool(row.recurring) or target["recurring"])
    row.state = "cancelled" if change.action == "cancelled" else "scheduled"
    row.actor, row.reason = change.actor, change.reason
    row.updated_at = change.confirmed_at = int(time.time())
    change.phase = "applied"
    if change.action in ("booked", "rescheduled"):
        from .client_archive import restore_after_booking
        restore_after_booking(session, change.chat_id, actor_id=change.actor_id)
    root = _standalone_root(change.operation_id)
    if root is not None and change.action in ("booked", "cancelled"):
        # If-Match allows only one attempt to win. In particular, a delayed
        # original PUT may beat an explicit retry with another reason/actor.
        session.query(MeetingHistoryChange).filter(
            MeetingHistoryChange.meeting_id == change.meeting_id,
            MeetingHistoryChange.phase == "pending",
            MeetingHistoryChange.action == change.action,
            MeetingHistoryChange.operation_id != change.operation_id,
            _attempt_family(root),
        ).update({MeetingHistoryChange.phase: "aborted"}, synchronize_session="fetch")
    _touch(session, change.chat_id)
    session.flush()
    return row.meeting_id


def _reconcile(session, event, chat_id=None):
    private = _private(event)
    marker = private.get(MARKER)
    if marker is None and isinstance(private.get("recurring_cancel_id"), str):
        marker = "recurring-cancel:" + private["recurring_cancel_id"]
    if marker is None and isinstance(private.get("recurring_replace_release"), str) and isinstance(event.get("id"), str):
        marker = ("replacement:" + private["recurring_replace_release"] + ":cancelled:"
                  + hashlib.sha256(event["id"].encode()).hexdigest())
    if not isinstance(marker, str) or not marker:
        return False
    change = session.get(MeetingHistoryChange, marker)
    if change is None or chat_id is not None and change.chat_id != chat_id:
        return False
    data = _payload(change)
    if data["calendar"] != _key():
        return False
    expected = data["before"] if change.action == "cancelled" else data["after"]
    try:
        observed = _snapshot(event, change.chat_id, owned=change.action != "cancelled")
    except HistoryConflict:
        return False
    if any(observed[field] != expected[field] for field in ("event_id", "start", "end")):
        return False
    if change.action == "cancelled" and _owner(event) is not None:
        return False
    if (change.phase == "aborted" and change.action in ("booked", "cancelled")
            and _standalone_root(change.operation_id) is not None):
        # A read made before a remote write completed may have left this
        # immutable attempt uncertain. Only its exact live marker proves it.
        if session.query(MeetingHistoryChange.operation_id).filter(
                _attempt_family(_standalone_root(change.operation_id)),
                MeetingHistoryChange.phase == "applied").first():
            return False  # Contradictory markers cannot replace a proved winner.
        change.phase = "pending"
    if change.phase == "pending":
        _finish(session, change)
    return change.phase == "applied"


def prepare(db, operation_id, chat_id, action, *, before=None, after=None, actor="client",
            actor_id=None, reason=None, recurring=None, session=None, retry_of=None):
    """Persist intent before Calendar; raw bodies are reduced to organizational data."""
    _chat(chat_id)
    if (not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 512
            or action not in _ACTIONS or actor not in _ACTORS
            or actor_id is not None and (type(actor_id) is not int or not 0 < actor_id < 2**63)
            or reason is not None and (not isinstance(reason, str) or len(reason) > 500)
            or recurring is not None and type(recurring) is not bool):
        raise HistoryConflict("Не удалось сохранить сведения об операции.")
    if action != "booked" and before is None or action != "cancelled" and after is None:
        raise HistoryConflict("Не хватает данных встречи.")
    key, timestamp = _key(), int(time.time())
    previous = _snapshot(before, chat_id, owned=action != "booked") if before is not None else None
    target = _snapshot(after, chat_id) if after is not None else None
    if recurring is not None:
        if previous is not None and action != "booked":
            previous["recurring"] = recurring
        if target is not None:
            target["recurring"] = recurring
    data = {"calendar": key, "before": previous, "after": target}
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
    with _transaction(db, session) as current:
        ensure_profile(current, chat_id)
        existing = current.get(MeetingHistoryChange, operation_id)
        if existing is not None:
            if (existing.chat_id, existing.action, existing.actor, existing.actor_id, existing.reason, existing.payload) != (
                    chat_id, action, actor, actor_id, reason, payload):
                raise HistoryConflict("Идентификатор операции уже использован.")
            if existing.phase == "aborted":
                raise HistoryConflict("Операция уже завершена иначе.")
            return operation_id
        if before is not None:
            _reconcile(current, before)
        row = None
        if retry_of is not None:
            if (_standalone_root(retry_of) != retry_of or _standalone_root(operation_id) != retry_of
                    or operation_id == retry_of or action not in ("booked", "cancelled")):
                raise HistoryConflict("Некорректная повторная попытка.")
            original = current.get(MeetingHistoryChange, retry_of)
            if (original is None or (original.chat_id, original.action) != (chat_id, action)
                    or _precondition(_payload(original), action) != _precondition(data, action)):
                raise HistoryConflict("Встреча изменилась. Откройте её заново.")
            if current.query(MeetingHistoryChange.operation_id).filter(
                    _attempt_family(retry_of), MeetingHistoryChange.phase == "applied").first():
                raise HistoryConflict("Операция уже подтверждена. Откройте актуальные записи.")
            row = current.get(MeetingRecord, original.meeting_id)
            source = target if action == "booked" else previous
            if (row is None or row.chat_id != chat_id or row.calendar_key != key
                    or (row.event_id, row.start_iso, row.end_iso) !=
                    (source["event_id"], source["start"], source["end"])
                    or row.state not in ("pending", "scheduled", "uncertain")):
                raise HistoryConflict("Встреча изменилась. Откройте её заново.")
            current.query(MeetingHistoryChange).filter(
                _attempt_family(retry_of), MeetingHistoryChange.meeting_id == row.meeting_id,
                MeetingHistoryChange.phase == "pending",
            ).update({MeetingHistoryChange.phase: "aborted"}, synchronize_session="fetch")
            # Reuse the logical meeting, keeping each attempted reason immutable.
            row.state = "pending" if action == "booked" else "scheduled"
        elif action != "booked":
            row = _find(current, chat_id, key, previous)
        if row is None:
            row = _new(current, chat_id, key, target if action == "booked" else previous,
                       state="pending" if action == "booked" else "scheduled", source="bot", actor=actor, timestamp=timestamp)
        if current.query(MeetingHistoryChange.operation_id).filter_by(meeting_id=row.meeting_id, phase="pending").first():
            raise HistoryConflict("Предыдущее изменение встречи ещё проверяется.")
        if action != "booked":
            # A fresh, owned source may have had its duration/title edited in
            # Calendar. Capture that source before the write, without mistaking
            # a successful cancellation for an unfinishable stale end time.
            row.end_iso, row.identity = previous["end"], previous["identity"]
            row.recurring = int(bool(row.recurring) or previous["recurring"])
        sequence = (current.query(func.max(MeetingHistoryChange.sequence)).filter_by(meeting_id=row.meeting_id).scalar() or 0) + 1
        current.add(MeetingHistoryChange(operation_id=operation_id, meeting_id=row.meeting_id, chat_id=chat_id,
                                         action=action, phase="pending", actor=actor, actor_id=actor_id, reason=reason,
                                         payload=payload, created_at=timestamp, confirmed_at=None, sequence=sequence))
        _touch(current, chat_id)
        current.flush()
    return operation_id


async def prepare_standalone(db, operation_id, chat_id, action, **values):
    """An explicit retry needs a fresh unchanged Calendar precondition.

    This never repeats a write automatically. A distinct attempt keeps its own
    immutable reason/actor; the Calendar marker identifies the eventual winner.
    """
    if action not in ("booked", "cancelled") or _standalone_root(operation_id) != operation_id:
        raise HistoryConflict("Некорректная операция записи.")
    with _transaction(db) as session:
        _require_profile(session, chat_id)
        prior = session.get(MeetingHistoryChange, operation_id)
        retry = prior is not None
        if retry and (prior.chat_id, prior.action) != (chat_id, action):
            raise HistoryConflict("Встреча не принадлежит клиенту.")
    if not retry:
        return prepare(db, operation_id, chat_id, action, **values)
    desired = values.get("before") if action == "cancelled" else values.get("after")
    expected = _snapshot(desired, chat_id)
    try:
        live = await asyncio.wait_for(calendar.get_event(expected["event_id"]), timeout=20)
    except (CalendarServiceError, TimeoutError):
        raise HistoryUnavailable(_UNAVAILABLE) from None
    # Commit any proved original success even when the subsequent retry is
    # rejected as stale; rejecting inside this transaction would undo recovery.
    reconcile_event(db, chat_id, live)
    actual = _snapshot(live, chat_id, owned=action == "cancelled")
    if (not expected["etag"] or any(actual[field] != expected[field]
            for field in ("event_id", "etag", "start", "end"))
            or action == "booked" and _owner(live) is not None):
        raise HistoryConflict("Встреча изменилась. Откройте актуальный список записей.")
    attempt = operation_id + ":" + secrets.token_hex(16)
    return prepare(db, attempt, chat_id, action, retry_of=operation_id, **values)


def finish(db, operation_id, *, session=None):
    with _transaction(db, session) as current:
        change = current.get(MeetingHistoryChange, operation_id)
        if change is None:
            raise HistoryConflict("Операция не найдена.")
        return _finish(current, change)


def finish_safely(db, operation_id):
    try:
        finish(db, operation_id)
        return True
    except Exception as error:
        logger.warning("meeting_history_finish_pending error_type=%s", type(error).__name__)
        return False


def abort(db, operation_id, *, session=None):
    with _transaction(db, session) as current:
        change = current.get(MeetingHistoryChange, operation_id)
        if change is None:
            return False
        if change.phase == "applied":
            raise HistoryConflict("Подтверждённую историю нельзя отменить.")
        if change.phase == "aborted":
            return True
        change.phase = "aborted"
        _touch(current, change.chat_id)
        current.flush()
        return True


def reconcile_event(db, chat_id, event, *, session=None):
    with _transaction(db, session) as current:
        _require_profile(current, chat_id)
        return _reconcile(current, event, chat_id)


async def reconcile_pending_event(db, event_id):
    try:
        with db.get_session() as session:
            records = session.query(MeetingRecord.meeting_id).filter(MeetingRecord.event_id == event_id)
            pending = session.query(MeetingHistoryChange.operation_id).filter(
                MeetingHistoryChange.phase == "pending", MeetingHistoryChange.meeting_id.in_(records)).first()
        if pending is None:
            return False
        event = await asyncio.wait_for(calendar.get_event(event_id), timeout=20)
        with _transaction(db) as session:
            return _reconcile(session, event)
    except (SQLAlchemyError, CalendarServiceError, TimeoutError):
        raise HistoryUnavailable(_UNAVAILABLE) from None


def mark_uncertain(db, chat_id, event, *, session=None):
    snapshot, key = _snapshot(event, _chat(chat_id)), _key()
    with _transaction(db, session) as current:
        ensure_profile(current, chat_id)
        row = _find(current, chat_id, key, snapshot)
        if row is None:
            row = _new(current, chat_id, key, snapshot, state="uncertain", source="bot", actor="system", timestamp=int(time.time()))
        row.state, row.updated_at = "uncertain", int(time.time())
        _touch(current, chat_id)
        return row.meeting_id


def pending_event_batch(db, *, after=None, limit=10):
    """Cursor belongs to the bounded scheduler worker; empty tail means wrap."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise HistoryConflict("Некорректный размер очереди.")
    try:
        with db.get_session() as session:
            query = session.query(MeetingHistoryChange).filter_by(phase="pending")
            if after is not None:
                query = query.filter(MeetingHistoryChange.operation_id > after)
            rows = query.order_by(MeetingHistoryChange.operation_id).limit(limit).all()
            result = []
            for row in rows:
                try:
                    data = _payload(row)
                    event_id = (data["after"] or data["before"])["event_id"] if data["calendar"] == _key() else None
                except HistoryUnavailable:
                    event_id = None
                result.append((row.operation_id, event_id, row.chat_id))
            return tuple(result)
    except SQLAlchemyError:
        raise HistoryUnavailable(_UNAVAILABLE) from None


def _legacy_import(session, chat_id, profile, now):
    """Recover only explicit old cancellations; never guess transfer relationships.

    The short-lived activity journal has no duration, reason or reliable actor.
    These remain unknown. Old transfer chains without a logical ID are deliberately
    not fabricated. The UI always says pre-upgrade history can be incomplete.
    """
    if not profile.legacy_import_allowed:
        return 0, False
    rows = session.query(AppointmentActivity).filter(
        AppointmentActivity.chat_id == chat_id,
        AppointmentActivity.created_at < profile.created_at,
        AppointmentActivity.action == "cancelled",
    ).order_by(AppointmentActivity.created_at.desc(), AppointmentActivity.key).limit(1001).all()
    known = {row[0] for row in session.query(MeetingRecord.meeting_id).filter_by(
        chat_id=chat_id, source="legacy").all()}
    imported = 0
    for activity in rows[:1000]:
        if not isinstance(activity.event_id, str) or not activity.event_id or not activity.old_start:
            continue
        try:
            start = _iso(dt.datetime.fromisoformat(activity.old_start))
        except (ValueError, TypeError, HistoryConflict):
            continue
        meeting_id = hashlib.sha256((profile.generation + ":" + activity.key).encode()).hexdigest()[:32]
        if meeting_id in known:
            continue
        session.add(MeetingRecord(meeting_id=meeting_id, chat_id=chat_id, calendar_key=_key(),
                                  event_id=activity.event_id, start_iso=start, end_iso=None, identity=None,
                                  recurring=0, state="cancelled", source="legacy", actor="unknown", reason=None,
                                  created_at=activity.created_at, updated_at=activity.created_at))
        imported += 1
        known.add(meeting_id)
    return imported, len(rows) > 1000


def _refresh_changes(session, chat_id, snapshots):
    """Keep referenced changes alive in the identity map for batched recovery."""
    pending = session.query(MeetingHistoryChange).filter_by(chat_id=chat_id, phase="pending").all()
    changes = {change.operation_id: change for change in pending}
    markers = {_private(event).get(MARKER) for event, _ in snapshots.values()
               if isinstance(_private(event).get(MARKER), str)} - changes.keys()
    markers = sorted(markers)
    for offset in range(0, len(markers), 500):
        for change in session.query(MeetingHistoryChange).filter(
                MeetingHistoryChange.chat_id == chat_id,
                MeetingHistoryChange.operation_id.in_(markers[offset:offset + 500])).all():
            changes[change.operation_id] = change
    return changes


async def _owned_events(chat_id, upper, key):
    try:
        events = await asyncio.wait_for(calendar.list_events({
            "singleEvents": True, "showDeleted": False, "orderBy": "startTime", "maxResults": 250,
            "timeMax": upper.isoformat(), "privateExtendedProperty": f"telegram_chat_id={chat_id}",
            "fields": "nextPageToken,items(id,summary,status,start,end,created,etag,extendedProperties(private))",
        }, operation="получение истории встреч", max_pages=20), timeout=20)
    except (CalendarServiceError, TimeoutError):
        raise HistoryUnavailable(_UNAVAILABLE) from None
    if not isinstance(events, list) or len(events) > 5000 or key != _key():
        raise HistoryUnavailable(_UNAVAILABLE)
    return events


async def refresh(db, chat_id, now):
    """Import a complete, bounded owned snapshot once on section entry.

    Pagination subsequently reads SQLite only. Missing events become uncertain,
    not cancelled or absent. Partial/contradictory pages cause no bulk state edit.
    """
    now, chat_id, key = _now(now), _chat(chat_id), _key()
    with _transaction(db) as session:
        if has_pending_booking_operation(session, chat_id):
            raise HistoryUnavailable("Изменение записи ещё проверяется. Откройте историю позже.")
        profile = ensure_profile(session, chat_id, now=now)
        generation, revision, legacy, epoch = profile.generation, profile.revision, bool(profile.legacy_import_allowed), profile.created_at
    upper = now + dt.timedelta(days=366)
    events = await _owned_events(chat_id, upper, key)
    snapshots, contradicted, seen, skipped = {}, {}, {}, 0
    for event in events:
        if not isinstance(event, dict):
            raise HistoryUnavailable(_UNAVAILABLE)
        event_id = event.get("id")
        if isinstance(event_id, str):
            signature = (event.get("status"), event.get("start"), event.get("end"), event.get("summary"), event.get("extendedProperties"))
            if event_id in seen and seen[event_id] != signature:
                raise HistoryUnavailable(_UNAVAILABLE)
            seen[event_id] = signature
        if _owner(event) != chat_id or event.get("status", "confirmed") not in ("confirmed", "tentative"):
            skipped += 1
            continue
        try:
            snapshot = _snapshot(event, chat_id)
        except HistoryConflict:
            skipped += 1
            continue
        if appointment_source(event.get("summary")) != "bot":
            # A valid, owned occurrence with a changed title contradicts its old
            # attendance identity. Missing/malformed/foreign data is not evidence.
            if isinstance(event.get("summary"), str) and event["summary"].strip():
                contradicted[event_id] = snapshot
            skipped += 1
            continue
        snapshots[event_id] = (event, snapshot)
    imported, observed, changed = 0, set(), False
    with _transaction(db) as session:
        profile = session.get(MeetingHistoryProfile, chat_id)
        _require_profile(session, chat_id)
        if profile is None or profile.generation != generation:
            raise HistoryUnavailable("Профиль изменился. Откройте историю заново.")
        if profile.revision != revision:
            raise HistoryUnavailable("Записи изменились во время загрузки. Откройте историю заново.")
        if has_pending_booking_operation(session, chat_id):
            raise HistoryUnavailable("Изменение записи ещё проверяется. Откройте историю позже.")
        rows = session.query(MeetingRecord).filter(
            MeetingRecord.chat_id == chat_id, MeetingRecord.calendar_key == key,
            MeetingRecord.state.in_(("scheduled", "uncertain", "pending")),
        ).order_by(MeetingRecord.created_at.desc(), MeetingRecord.meeting_id).all()
        changes = _refresh_changes(session, chat_id, snapshots)
        for event, _ in snapshots.values():
            # Unknown markers cannot reconcile. Avoid one SELECT per event while
            # retaining the normal verified, idempotent history recovery path.
            marker = _private(event).get(MARKER)
            if isinstance(marker, str) and marker in changes:
                _reconcile(session, event, chat_id)
        pending_meetings = {change.meeting_id for change in changes.values() if change.phase == "pending"}
        by_occurrence = {}
        for row in rows:
            if row.state in ("scheduled", "uncertain"):
                by_occurrence.setdefault((row.event_id, row.start_iso), row)
        for event, snapshot in snapshots.values():
            row = by_occurrence.get((snapshot["event_id"], snapshot["start"]))
            if row is None:
                if not legacy:
                    try:
                        created = _date(event.get("created"))
                        if created is None or created.timestamp() < epoch:
                            skipped += 1
                            continue
                    except HistoryUnavailable:
                        skipped += 1
                        continue
                # A marker that cannot yet reconcile must not become a second card.
                marker = _private(event).get(MARKER)
                pending = changes.get(marker) if isinstance(marker, str) else None
                if pending is not None and pending.chat_id == chat_id and pending.phase == "pending":
                    skipped += 1
                    continue
                row = _new(session, chat_id, key, snapshot, state="scheduled", source="calendar", actor="unknown",
                           timestamp=int(now.timestamp()))
                imported += 1
                changed = True
                rows.append(row)
                by_occurrence[(row.event_id, row.start_iso)] = row
            else:
                previous = (row.end_iso, row.identity, row.recurring, row.state)
                current = (snapshot["end"], snapshot["identity"], int(bool(row.recurring) or snapshot["recurring"]),
                           row.state if row.meeting_id in pending_meetings else "scheduled")
                if previous != current:
                    row.end_iso, row.identity, row.recurring, row.state = current
                    row.updated_at = int(now.timestamp())
                    changed = True
            observed.add(row.meeting_id)
        for row in rows:
            contradiction = contradicted.get(row.event_id)
            if (contradiction is not None and row.meeting_id not in pending_meetings
                    and row.state in ("scheduled", "uncertain")
                    and (row.start_iso, row.end_iso) == (contradiction["start"], contradiction["end"])
                    and (row.state != "uncertain" or row.identity is not None)):
                row.state, row.identity, row.updated_at = "uncertain", None, int(now.timestamp())
                changed = True
        # A malformed owned result means this snapshot cannot authoritatively
        # establish absence. Keep prior evidence and report the omission instead.
        if not skipped:
            upper_iso = _iso(upper)
            for row in rows:
                if (row.meeting_id not in observed and row.meeting_id not in pending_meetings
                        and row.state == "scheduled" and row.end_iso is not None and row.end_iso <= upper_iso):
                    row.state, row.updated_at = "uncertain", int(now.timestamp())
                    changed = True
        legacy_count, truncated = _legacy_import(session, chat_id, profile, now)
        imported += legacy_count
        if changed or legacy_count:
            _touch(session, chat_id)
    return RefreshResult(imported, skipped, bool(legacy or skipped or truncated), now)


def _attendance_match():
    return exists().where(and_(
        SessionAttendance.calendar_key == MeetingRecord.calendar_key,
        SessionAttendance.event_id == MeetingRecord.event_id,
        SessionAttendance.chat_id == MeetingRecord.chat_id,
        SessionAttendance.start_iso == MeetingRecord.start_iso,
        SessionAttendance.end_iso == MeetingRecord.end_iso,
        SessionAttendance.identity == MeetingRecord.identity,
        SessionAttendance.no_show == 1,
    ))


def _completed(session, chat_id, now):
    """Only identifiable, ended sessions in this calendar, without a pending change or no-show."""
    return session.query(
        MeetingRecord.event_id, MeetingRecord.start_iso, MeetingRecord.end_iso, MeetingRecord.identity,
        MeetingHistoryProfile.generation,
    ).join(MeetingHistoryProfile, MeetingHistoryProfile.chat_id == MeetingRecord.chat_id).filter(
        MeetingRecord.chat_id == _chat(chat_id), MeetingRecord.calendar_key == _key(),
        MeetingRecord.state == "scheduled", MeetingRecord.source.in_(("bot", "calendar")),
        MeetingRecord.identity.isnot(None), MeetingRecord.start_iso < MeetingRecord.end_iso,
        MeetingRecord.end_iso <= _iso(now), ~_attendance_match(), ~_pending(),
    ).order_by(MeetingRecord.end_iso.desc())


def still_completed(session, chat_id, proof):
    if not proof:
        return False
    return _completed(session, chat_id, _now()).filter(
        MeetingHistoryProfile.generation == proof.generation,
        MeetingRecord.event_id == proof.event_id, MeetingRecord.identity == proof.identity,
        MeetingRecord.start_iso == proof.start_iso, MeetingRecord.end_iso == proof.end_iso,
    ).first() is not None


def _matches_completed(proof, event, chat_id):
    if (not isinstance(event, dict) or event.get("status", "confirmed") != "confirmed"
            or appointment_source(event.get("summary")) != "bot"):
        return False
    try:
        snapshot = _snapshot(event, chat_id)
    except HistoryConflict:
        return False
    return (proof.event_id == snapshot["event_id"] and proof.identity == snapshot["identity"]
            and proof.start_iso == snapshot["start"] and proof.end_iso == snapshot["end"])


async def completed_session(db, chat_id, *, verify=False):
    """Use local history in menus and verify the actual occurrence before granting extra slots."""
    now = _now()
    with db.get_session() as session:
        profile = session.get(MeetingHistoryProfile, _chat(chat_id))
        if not profile:
            return None
        legacy = bool(profile.legacy_import_allowed)
        proof = _completed(session, chat_id, now).first()
    if not proof and legacy:
        # Existing clients need not open history first. A re-created profile has no legacy access.
        await refresh(db, chat_id, now)
        with db.get_session() as session:
            proof = _completed(session, chat_id, now).first()
    if not proof or not verify:
        return proof
    if _matches_completed(proof, await calendar.get_event(proof.event_id), chat_id):
        return proof

    # A recent event may have changed externally. Check older candidates in one bounded
    # calendar listing rather than one network request per past session.
    with db.get_session() as session:
        older = _completed(session, chat_id, now).filter(MeetingRecord.event_id != proof.event_id).all()
    if older:
        events = await _owned_events(chat_id, now, _key())
        by_id = {e["id"]: e for e in events if isinstance(e, dict) and isinstance(e.get("id"), str)}
        return next((row for row in older if _matches_completed(row, by_id.get(row.event_id), chat_id)), None)
    return None


def _moved():
    return exists().where(and_(MeetingHistoryChange.meeting_id == MeetingRecord.meeting_id,
                              MeetingHistoryChange.phase == "applied", MeetingHistoryChange.action == "rescheduled"))


def _pending():
    return exists().where(and_(MeetingHistoryChange.meeting_id == MeetingRecord.meeting_id,
                              MeetingHistoryChange.phase == "pending"))


def _meeting(row, no_show, moved, pending, now):
    start, end = _date(row.start_iso), _date(row.end_iso)
    if row.state == "cancelled":
        status = "cancelled"
    elif row.state == "uncertain" or pending:
        status = "uncertain"
    elif end is not None and end <= now:
        status = "no_show" if no_show else "past"
    else:
        status = "upcoming"
    return Meeting(row.meeting_id, row.event_id, start, end, status, bool(row.recurring), bool(moved), row.actor, row.reason)


def _query(session, chat_id):
    return session.query(MeetingRecord, _attendance_match(), _moved(), _pending()).filter(
        MeetingRecord.chat_id == chat_id, MeetingRecord.calendar_key == _key(), MeetingRecord.state != "pending")


def _historical(query, now):
    return query.filter(or_(MeetingRecord.state == "cancelled", MeetingRecord.end_iso <= _iso(now),
                            and_(MeetingRecord.state == "uncertain", MeetingRecord.start_iso <= _iso(now))))


def list_meetings(db, chat_id, *, now, offset=0, limit=5, start_date=None, end_date=None, exceptions_only=False):
    now = _now(now)
    if type(offset) is not int or not 0 <= offset <= 100000 or type(limit) is not int or not 1 <= limit <= 20:
        raise HistoryConflict("Откройте историю заново.")
    if (start_date is not None and type(start_date) is not dt.date or end_date is not None and type(end_date) is not dt.date
            or start_date is not None and end_date is not None and start_date > end_date):
        raise HistoryConflict("Проверьте выбранный период.")
    try:
        with db.get_session() as session:
            _require_profile(session, chat_id)
            query = _historical(_query(session, chat_id), now)
            low, high = query.with_entities(func.min(MeetingRecord.start_iso), func.max(MeetingRecord.start_iso)).one()
            if start_date is not None:
                query = query.filter(MeetingRecord.start_iso >= _iso(MOSCOW.localize(dt.datetime.combine(start_date, dt.time.min))))
            if end_date is not None:
                query = query.filter(MeetingRecord.start_iso <= _iso(MOSCOW.localize(dt.datetime.combine(end_date, dt.time.max))))
            if exceptions_only:
                query = query.filter(or_(MeetingRecord.state == "cancelled", _attendance_match()))
            rows = query.order_by(MeetingRecord.start_iso.desc(), MeetingRecord.meeting_id).offset(offset).limit(limit + 1).all()
            return MeetingPage(tuple(_meeting(*row, now) for row in rows[:limit]), len(rows) > limit,
                               _date(low).astimezone(MOSCOW).date() if low else None,
                               max(now.astimezone(MOSCOW).date(), _date(high).astimezone(MOSCOW).date()) if high else now.astimezone(MOSCOW).date())
    except SQLAlchemyError:
        raise HistoryUnavailable(_UNAVAILABLE) from None


def detail(db, chat_id, meeting_id, *, now):
    now = _now(now)
    if not isinstance(meeting_id, str) or re.fullmatch(r"[0-9a-f]{32}", meeting_id) is None:
        return None
    try:
        with db.get_session() as session:
            _require_profile(session, chat_id)
            row = _query(session, chat_id).filter(MeetingRecord.meeting_id == meeting_id).first()
            if row is None:
                return None
            changes = session.query(MeetingHistoryChange).filter_by(
                meeting_id=meeting_id, chat_id=chat_id, phase="applied").order_by(
                    MeetingHistoryChange.sequence.desc()).limit(101).all()
            result = []
            for change in reversed(changes[:100]):
                data = _payload(change)
                result.append(Change(change.action, dt.datetime.fromtimestamp(change.confirmed_at or change.created_at, dt.timezone.utc),
                                     change.actor, _date(data["before"]["start"]) if data["before"] else None,
                                     _date(data["after"]["start"]) if data["after"] else None, change.reason))
            return MeetingDetail(_meeting(*row, now), tuple(result), len(changes) > 100)
    except SQLAlchemyError:
        raise HistoryUnavailable(_UNAVAILABLE) from None


def detail_for_event(db, chat_id, event, *, now):
    """Existing upcoming card can show its chain without another Calendar call."""
    try:
        snapshot = _snapshot(event, _chat(chat_id))
    except HistoryConflict:
        return None
    try:
        with db.get_session() as session:
            _require_profile(session, chat_id)
            row = _find(session, chat_id, _key(), snapshot)
            if row is None or row.end_iso != snapshot["end"]:
                return None
            meeting_id = row.meeting_id
        return detail(db, chat_id, meeting_id, now=now)
    except SQLAlchemyError:
        raise HistoryUnavailable(_UNAVAILABLE) from None


def settle_uncertain(db, operation_id, *, session=None):
    """Called only under the client's operation lock after read-only recovery.

    Standalone marker loss is not proof of either cancellation or booking. Keep
    that uncertainty visible, but do not leave an unresolvable write lock forever.
    Durable reschedule/recurring journals must be resolved by their own protocol.
    """
    with _transaction(db, session) as current:
        change = current.get(MeetingHistoryChange, operation_id)
        if change is None or change.phase != "pending":
            return False
        if change.action == "rescheduled":
            return False
        row = current.get(MeetingRecord, change.meeting_id)
        if row is None or row.chat_id != change.chat_id:
            raise HistoryConflict("История встречи изменилась.")
        row.state, row.updated_at = "uncertain", int(time.time())
        change.phase = "aborted"
        _touch(current, change.chat_id)
        current.flush()
        return True


def summary(db, chat_id, now, *, include_upcoming=True):
    now = _now(now)
    try:
        with db.get_session() as session:
            _require_profile(session, chat_id)
            query = _query(session, chat_id).filter(MeetingRecord.state == "scheduled", ~_pending())
            last = query.filter(MeetingRecord.end_iso <= _iso(now)).order_by(MeetingRecord.start_iso.desc()).first()
            upcoming = (query.filter(MeetingRecord.start_iso >= _iso(now)).order_by(MeetingRecord.start_iso).first()
                        if include_upcoming else None)
            return (_meeting(*last, now) if last else None, _meeting(*upcoming, now) if upcoming else None)
    except SQLAlchemyError:
        raise HistoryUnavailable(_UNAVAILABLE) from None
