"""Bulk actions with fresh, content-free confirmation snapshots."""
from dataclasses import dataclass
import hashlib
import json
import secrets
import time

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError

from .database_models import Client, NotificationOutbox
from .therapy_goals import GoalRejected, authorize, begin_write, models_for, profile


@dataclass(frozen=True)
class DataPreview:
    chat_id: int
    generation: str
    kind: str
    goals: int
    practices: int
    fingerprint: str


def _authorize_action(chat_id, kind, therapist_id):
    if therapist_id is None:
        authorize(chat_id, chat_id)
    else:
        if kind != "reminders":
            raise GoalRejected("Это действие недоступно из настроек напоминаний.")
        authorize(therapist_id, chat_id, admin=True)


def _snapshot(session, actor_id, kind, *, admin=False):
    if kind not in ("therapy", "reminders"):
        raise GoalRejected("Откройте раздел заново.")
    owner = profile(session, actor_id, admin=admin)
    evidence, counts = [owner.generation, kind], []
    for category in ("goals", "practices"):
        card, preference = models_for(category)
        if kind == "therapy":
            rows = session.query(card.goal_id, card.version).filter_by(chat_id=actor_id).order_by(card.goal_id).all()
            evidence.append([tuple(row) for row in rows])
            counts.append(len(rows))
        else:
            counts.append(0)
        row = session.get(preference, actor_id)
        evidence.append((row.generation, row.version) if row else None)
    if kind == "reminders":
        client = session.get(Client, actor_id)
        evidence.append((client.reminder_hours, client.second_reminder_hours, client.next_booking_hours,
                         client.next_booking_since))
    fingerprint = hashlib.sha256(json.dumps(evidence, separators=(",", ":")).encode()).hexdigest()
    return DataPreview(actor_id, owner.generation, kind, *counts, fingerprint)


def preview(db, actor_id, kind, *, therapist_id=None):
    _authorize_action(actor_id, kind, therapist_id)
    try:
        with db.get_session() as session:
            return _snapshot(session, actor_id, kind, admin=therapist_id is not None)
    except SQLAlchemyError:
        raise GoalRejected("Не удалось проверить данные. Попробуйте позже.") from None


def apply_confirmed(db, actor_id, expected, *, therapist_id=None):
    """Caller coordinates with delivery; one transaction checks and changes data."""
    if not isinstance(expected, DataPreview) or expected.chat_id != actor_id:
        raise GoalRejected("Откройте раздел заново.")
    _authorize_action(actor_id, expected.kind, therapist_id)
    now = int(time.time())
    try:
        with db.get_session() as session, session.begin():
            begin_write(session)
            if _snapshot(session, actor_id, expected.kind, admin=therapist_id is not None) != expected:
                raise GoalRejected("Данные уже изменились. Откройте действие заново и проверьте подтверждение.")
            kinds = ["therapy_goals", "therapy_practices"]
            for category in ("goals", "practices"):
                card, preference = models_for(category)
                if expected.kind == "therapy":
                    session.query(card).filter_by(chat_id=actor_id).delete(synchronize_session=False)
                row = session.get(preference, actor_id)
                if row is not None:
                    row.weekdays_mask, row.next_due_at, row.version = 0, None, secrets.token_hex(16)
            if expected.kind == "reminders":
                client = session.get(Client, actor_id)
                client.reminder_hours = client.second_reminder_hours = client.next_booking_hours = None
                kinds.append("next_booking")
            # Keep deduplication evidence, erase queued optional payloads only.
            # Booking/cancellation/transfer results and therapist messages survive.
            session.execute(update(NotificationOutbox).where(
                NotificationOutbox.recipient_id == actor_id,
                NotificationOutbox.kind.in_(kinds), NotificationOutbox.recipient_is_client == 1,
                NotificationOutbox.status.in_(("pending", "sending")),
            ).values(status="suppressed", text="", markup_json=None, lease_token=None, lease_until=None,
                     updated_at=now, error_category="client_bulk_action"))
    except SQLAlchemyError:
        raise GoalRejected("Не удалось подтвердить изменение. Откройте раздел и проверьте результат.") from None
