"""Minimal organizational history, without clinical notes or cancellation text."""

import datetime as dt
import hashlib
import logging
import time

from sqlalchemy.dialects.sqlite import insert

from .database_models import AppointmentActivity, Client

logger = logging.getLogger(__name__)
RETENTION_DAYS = 180
ACTIONS = frozenset({"booked", "cancelled", "rescheduled"})


def _start(value):
    if value is None:
        return None
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("History dates must include a timezone")
    return parsed.isoformat()


def record(session, chat_id, action, identity, *, event_id=None, old_start=None, new_start=None):
    """Append once inside the caller's transaction; no await or Calendar writes."""
    if action not in ACTIONS or not isinstance(identity, str) or not identity:
        raise ValueError("Invalid activity")
    if session.get(Client, chat_id) is None:
        return False  # Never recreate metadata for a deleted profile.
    key = hashlib.sha256(f"{chat_id}:{action}:{identity}".encode()).hexdigest()
    session.execute(insert(AppointmentActivity).values(
        key=key, chat_id=chat_id, action=action, event_id=event_id,
        old_start=_start(old_start), new_start=_start(new_start), created_at=int(time.time()),
    ).on_conflict_do_nothing(index_elements=["key"]))
    return True


def record_safely(db, chat_id, action, identity, **values):
    """Calendar already succeeded: a history failure must not invite a repeat."""
    if db is None:
        return False
    try:
        with db.get_session() as session:
            recorded = record(session, chat_id, action, identity, **values)
            session.commit()
            return recorded
    except Exception as error:
        logger.error("appointment_history_failed action=%s error_type=%s", action, type(error).__name__)
        return False


def recent(db, chat_id, limit=10):
    limit = max(1, min(int(limit), 30))
    with db.get_session() as session:
        rows = session.query(AppointmentActivity).filter(
            AppointmentActivity.chat_id == chat_id,
            AppointmentActivity.created_at >= int(time.time()) - RETENTION_DAYS * 86400,
        ).order_by(AppointmentActivity.created_at.desc(), AppointmentActivity.key).limit(limit).all()
        return [{name: getattr(row, name) for name in (
            "action", "event_id", "old_start", "new_start", "created_at",
        )} for row in rows]


def cleanup(db):
    with db.get_session() as session:
        count = session.query(AppointmentActivity).filter(
            AppointmentActivity.created_at < int(time.time()) - RETENTION_DAYS * 86400,
        ).delete(synchronize_session=False)
        session.commit()
        return count
