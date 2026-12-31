"""Durable first-booking shortcut and preparation note, never a new first on retry."""

import hashlib
import time
import uuid
from contextlib import nullcontext

from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .database_models import AppointmentActivity, Client, ClientBookingState
from .therapist_profile import FIRST_SESSION_PREPARATION_TEXT


def booking_operation(notification_key):
    """Bind first-operation identity to exactly one recipient's notification."""
    return hashlib.sha256(notification_key.encode("utf-8")).hexdigest()


def enqueue_confirmed_booking(
        db, notifications, chat_id, notification_key, text, recipient_id, *, history_identity, session=None,
):
    """After a confirmed Calendar booking or explicit review, never a send fallback.

    The client PK serializes contenders across service instances. The marker
    and outbox rows share one transaction, so an enqueue failure cannot consume
    a successfully queued shortcut/note. Existing/legacy markers are never replaced.
    Calendar and SQLite are not a distributed transaction: prior persisted
    activity is an additional conservative guard after an earlier queue failure.
    """
    operation = booking_operation(notification_key)
    current_history_key = hashlib.sha256(f"{chat_id}:booked:{history_identity}".encode()).hexdigest()
    own_transaction = session is None
    with (db.get_session() if own_transaction else nullcontext(session)) as session:
        if own_transaction:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if session.scalar(select(Client.chat_id).where(Client.chat_id == chat_id)) is None:
            return None  # Never recreate metadata for a deleted profile.
        state = session.get(ClientBookingState, chat_id)
        new_first = False
        if state is None:
            prior = session.execute(select(AppointmentActivity.key).where(
                AppointmentActivity.chat_id == chat_id,
                AppointmentActivity.action == "booked",
                AppointmentActivity.key != current_history_key,
            ).limit(1)).first()
            state = ClientBookingState(
                chat_id=chat_id, first_operation=None if prior else operation,
                setup_token=None if prior else uuid.uuid4().hex,
                created_at=int(time.time()),
            )
            session.add(state)
            session.flush()
            new_first = state.first_operation == operation
        key = None
        if notifications is not None and recipient_id:
            markup = None
            if state.first_operation == operation and state.setup_token:
                markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                    "Добавить ссылку", callback_data=f"admin_link:first:{state.setup_token}",
                )]])
            key = notifications.enqueue(
                notification_key, recipient_id, text, subject_id=chat_id,
                session=session, reply_markup=markup,
            )
        if new_first and notifications is not None:
            # Only the transaction establishing a first booking creates this
            # informational notice. Recovery of an old marker (even after outbox
            # retention) must not send it again or backfill existing clients.
            notifications.enqueue(
                f"first_session:{state.setup_token}", chat_id,
                FIRST_SESSION_PREPARATION_TEXT, subject_id=chat_id, session=session,
            )
        if own_transaction:
            session.commit()
        return key
