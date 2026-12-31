"""Persist business notifications before attempting Telegram delivery.

Leases prevent concurrent workers from sending the same pending item. Telegram
does not accept idempotency keys: a crash after a successful send but before the
SQLite acknowledgement can cause a duplicate on recovery. We prefer bounded
retry to silently losing the message and never claim exactly-once delivery.
The optional first-session preparation note is the exception: a single attempt
is persisted before sending, and an ambiguous result is never retried.
"""

import datetime
import json
import logging
import math
import re
import time
import uuid
from contextlib import AsyncExitStack, contextmanager

from sqlalchemy import and_, func, literal, literal_column, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from telegram import ForceReply, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from .database_models import BlockedUser, Client, NotificationOutbox


logger = logging.getLogger(__name__)
STATUSES = ("pending", "sending", "sent", "failed", "suppressed")
TERMINAL = ("sent", "failed", "suppressed")
NON_BLOCKING_KINDS = ("next_booking", "therapy_goals", "therapy_practices", "first_session")
SINGLE_ATTEMPT_KINDS = ("first_session",)


class NotificationDeferred(Exception):
    """A valid message is not due yet; this is not a failed delivery attempt."""

    def __init__(self, seconds):
        self.seconds = max(1, min(8 * 86400, math.ceil(seconds)))
        super().__init__("Notification delivery deferred")


def acknowledge_confirmation(service, key):
    """A failed local ack must not turn an already delivered result into an error."""
    try:
        return service.acknowledge(key)
    except Exception as error:
        logger.error("Notification acknowledgement failed: %s.", type(error).__name__)
        return False


class NotificationService:
    def __init__(self, db, *, clock=time.time, lease_seconds=120, max_attempts=5,
                 retry_base_seconds=30, batch_size=50):
        self.db = db
        self.clock = clock
        self.lease_seconds = max(1, int(lease_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.retry_base_seconds = max(1, int(retry_base_seconds))
        self.batch_size = max(1, min(100, int(batch_size)))
        self._active_deliveries = 0
        self._validators = {}
        self._delivery_guards = {}

    def register_validator(self, kind, validator):
        """Register a read-only freshness check for a typed notification kind."""
        if not callable(validator):
            raise ValueError("A notification validator must be callable.")
        self._validators[kind] = validator

    def register_delivery_guard(self, kind, guard):
        """Optional async context held through validation and the actual send."""
        if not callable(guard):
            raise ValueError("A notification guard must be callable.")
        self._delivery_guards[kind] = guard

    @property
    def is_running(self):
        """Let same-process profile operations avoid an in-flight Telegram send."""
        return self._active_deliveries > 0

    @contextmanager
    def _session(self, supplied=None):
        if supplied is not None:
            yield supplied
            supplied.flush()
        else:
            with self.db.get_session() as session:
                with session.begin():
                    yield session

    def enqueue(self, key, recipient_id, text, *, subject_id=None, session=None, reply_markup=None):
        """First message wins; an optional caller transaction owns the commit."""
        if not isinstance(key, str) or not key or len(key) > 512 or not isinstance(text, str) or not text:
            raise ValueError("Notification key and text must be nonempty strings within allowed limits.")
        recipient_id = int(recipient_id)
        subject_id = int(subject_id) if subject_id is not None else None
        markup = reply_markup.to_dict() if hasattr(reply_markup, "to_dict") else reply_markup
        markup_json = json.dumps(markup, ensure_ascii=False) if markup is not None else None
        kind = key.split(":", 1)[0]
        if re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", kind) is None:
            kind = "notification"
        now = int(self.clock())
        with self._session(session) as db_session:
            db_session.flush()
            recipient_is_client = select(Client.chat_id).where(Client.chat_id == recipient_id).exists()
            inserted = db_session.execute(insert(NotificationOutbox).values(
                key=key, recipient_id=recipient_id, subject_id=subject_id,
                recipient_is_client=recipient_is_client, kind=kind,
                text=text, markup_json=markup_json, status="pending", attempts=0,
                due_at=now, created_at=now, updated_at=now,
            ).on_conflict_do_nothing(index_elements=["key"]))
            if inserted.rowcount != 1:
                existing = db_session.execute(select(
                    NotificationOutbox.recipient_id, NotificationOutbox.subject_id,
                ).where(NotificationOutbox.key == key)).one()
                if existing.recipient_id != recipient_id or existing.subject_id != subject_id:
                    raise ValueError("Notification key is already assigned to a different recipient or subject.")
        return key

    def acknowledge(self, key):
        """Acknowledge a successful UI result only before a sender has claimed it."""
        with self._session() as session:
            result = session.execute(update(NotificationOutbox).where(
                NotificationOutbox.key == key, NotificationOutbox.status == "pending",
            ).values(status="sent", updated_at=int(self.clock()), error_category=None))
            return bool(result.rowcount)

    @staticmethod
    def _eligible(now):
        return or_(
            and_(NotificationOutbox.status == "pending", NotificationOutbox.due_at <= now),
            and_(NotificationOutbox.status == "sending", NotificationOutbox.lease_until <= now),
        )

    @staticmethod
    def _no_earlier_pending():
        # This SQLite table has a string primary key, so its implicit rowid
        # records insertion order even for several notifications in one second.
        # Business confirmations retain FIFO. An optional next-booking nudge
        # postponed until morning, or a queued preparation note, must
        # never hold up a booking/cancellation.
        earlier = NotificationOutbox.__table__.alias("earlier_notification")
        return ~select(1).select_from(earlier).where(
            earlier.c.recipient_id == NotificationOutbox.recipient_id,
            earlier.c.status.in_(("pending", "sending")),
            or_(earlier.c.kind.not_in(NON_BLOCKING_KINDS), earlier.c.status == "sending",
                NotificationOutbox.kind.in_(NON_BLOCKING_KINDS)),
            literal_column("earlier_notification.rowid") < literal_column("notification_outbox.rowid"),
        ).exists()

    def _claim(self, key=None):
        now = int(self.clock())
        exhausted = or_(
            NotificationOutbox.attempts >= self.max_attempts,
            and_(NotificationOutbox.kind.in_(SINGLE_ATTEMPT_KINDS), NotificationOutbox.attempts >= 1),
        )
        with self._session() as session:
            filters = [self._eligible(now)]
            if key is not None:
                filters.append(NotificationOutbox.key == key)
            # Empty/not-due queues need no SQLite writer lock. Include exhausted
            # rows here so crash recovery below can still make them terminal.
            if not session.execute(select(
                select(NotificationOutbox.key).where(*filters).exists(),
            )).scalar_one():
                return None
            # A process dying on its last attempt must not create endless retries.
            # Preparation notes also stop after an expired first lease: the
            # previous process may have sent one without persisting the reply.
            session.execute(update(NotificationOutbox).where(
                *filters, exhausted,
            ).values(status="failed", lease_until=None, lease_token=None,
                     updated_at=now, error_category="attempts_exhausted"))
            candidate = session.execute(select(NotificationOutbox.key).where(
                *filters, ~exhausted,
                self._no_earlier_pending(),
            ).order_by(literal_column("notification_outbox.rowid")).limit(1)).scalar_one_or_none()
            if candidate is None:
                return None
            token = uuid.uuid4().hex
            result = session.execute(update(NotificationOutbox).where(
                NotificationOutbox.key == candidate, self._eligible(now),
                ~exhausted,
                self._no_earlier_pending(),
            ).values(status="sending", lease_token=token, lease_until=now + self.lease_seconds,
                     attempts=NotificationOutbox.attempts + 1, updated_at=now))
            if not result.rowcount:
                return None
            row = session.get(NotificationOutbox, candidate)
            # Copy scalar values so no expired ORM row escapes the transaction.
            return {column.name: getattr(row, column.name) for column in NotificationOutbox.__table__.columns}

    def _suppression_reason(self, row):
        # Only current lease/access evidence is needed here, not message bodies
        # or profiles. One snapshot is read again after any awaited validator.
        recipient_exists = (select(Client.chat_id).where(Client.chat_id == row["recipient_id"]).exists()
                            if row["recipient_is_client"] else literal(True))
        subject_exists = (select(Client.chat_id).where(Client.chat_id == row["subject_id"]).exists()
                          if row["subject_id"] is not None else literal(True))
        with self.db.get_session() as session:
            current = session.execute(select(
                NotificationOutbox.status, NotificationOutbox.lease_token,
                select(BlockedUser.chat_id).where(
                    BlockedUser.chat_id == row["recipient_id"],
                ).exists().label("recipient_blocked"),
                recipient_exists.label("recipient_exists"), subject_exists.label("subject_exists"),
            ).where(NotificationOutbox.key == row["key"])).one_or_none()
            if current is None or current.status != "sending" or current.lease_token != row["lease_token"]:
                return "cancelled"
            if current.recipient_blocked:
                return "recipient_blocked"
            if not current.recipient_exists:
                return "recipient_deleted"
            if not current.subject_exists:
                return "subject_deleted"
        return None

    def _finish(self, row, status, category=None, delay=0, *, deferred=False):
        now = int(self.clock())
        values = dict(status=status, error_category=category, lease_token=None,
                      lease_until=None, updated_at=now, due_at=now + math.ceil(delay))
        if status == "suppressed":
            values.update(text="", markup_json=None)
        if deferred:
            values["attempts"] = max(0, row["attempts"] - 1)
        with self._session() as session:
            return bool(session.execute(update(NotificationOutbox).where(
                NotificationOutbox.key == row["key"], NotificationOutbox.status == "sending",
                NotificationOutbox.lease_token == row["lease_token"],
            ).values(**values)).rowcount)

    def _renew_lease(self, row):
        """A slow validator must not leave an expired lease for Telegram I/O."""
        with self._session() as session:
            return bool(session.execute(update(NotificationOutbox).where(
                NotificationOutbox.key == row["key"], NotificationOutbox.status == "sending",
                NotificationOutbox.lease_token == row["lease_token"],
            ).values(lease_until=int(self.clock()) + self.lease_seconds)).rowcount)

    @staticmethod
    def _markup(serialized, bot):
        if serialized is None:
            return None
        data = json.loads(serialized)
        for field, markup_type in (("inline_keyboard", InlineKeyboardMarkup),
                                   ("keyboard", ReplyKeyboardMarkup),
                                   ("remove_keyboard", ReplyKeyboardRemove),
                                   ("force_reply", ForceReply)):
            if field in data:
                return markup_type.de_json(data, bot)
        raise ValueError("Unsupported stored reply markup")

    async def deliver(self, bot, *, key=None):
        """Send a bounded batch of due messages; retries do not sleep in the job."""
        self._active_deliveries += 1
        try:
            return await self._deliver(bot, key=key)
        finally:
            self._active_deliveries -= 1

    async def _deliver(self, bot, *, key=None):
        stats = dict(sent=0, retry=0, failed=0, suppressed=0)
        for _ in range(1 if key is not None else self.batch_size):
            row = self._claim(key)
            if row is None:
                break
            reason = self._suppression_reason(row)
            if reason:
                self._finish(row, "suppressed", reason)
                stats["suppressed"] += 1
                continue
            delay = min(self.retry_base_seconds * 2 ** (row["attempts"] - 1), 3600)
            category, terminal = None, False
            validating = False
            stack = AsyncExitStack()
            try:
                guard = self._delivery_guards.get(row["kind"])
                if row["kind"] == "next_booking" and guard is None:
                    raise RuntimeError("Notification delivery guard is not configured.")
                if guard is not None:
                    await stack.enter_async_context(guard(row))
                validator = self._validators.get(row["kind"])
                if row["kind"] in ("waitlist", "therapist_digest", "next_booking", "therapy_goals", "therapy_practices") or validator is not None:
                    validating = True
                    if validator is None:
                        raise RuntimeError("Notification validator is not configured.")
                    if not await validator(row):
                        self._finish(row, "suppressed", "stale_offer")
                        stats["suppressed"] += 1
                        continue
                    # Calendar validation yields: the profile or queue may have
                    # changed while awaiting it. Recheck just before Telegram.
                    reason = self._suppression_reason(row)
                    if reason or not self._renew_lease(row):
                        # Renew only the still-owned lease: never revive an
                        # offer cancelled or reclaimed during validation.
                        self._finish(row, "suppressed", reason or "lease_lost")
                        stats["suppressed"] += 1
                        continue
                    validating = False
                kwargs = dict(chat_id=row["recipient_id"], text=row["text"])
                if row["kind"] in ("therapist_digest", "admin_message", "therapy_goals", "therapy_practices"):
                    kwargs.update(protect_content=True, parse_mode=None, disable_web_page_preview=True)
                if row["markup_json"] is not None:
                    kwargs["reply_markup"] = self._markup(row["markup_json"], bot)
                await bot.send_message(**kwargs)
            except NotificationDeferred as deferred:
                self._finish(row, "pending", "deferred", deferred.seconds, deferred=True)
                stats["retry"] += 1
                continue
            except Forbidden:
                category, terminal = "forbidden", True
            except BadRequest:
                category, terminal = "bad_request", True
            except RetryAfter as error:
                category = "rate_limit"
                wait = error.retry_after
                wait = wait.total_seconds() if isinstance(wait, datetime.timedelta) else float(wait)
                delay = max(delay, wait + 1)
            except NetworkError:
                category = "network"
            except TelegramError:
                category = "telegram"
            except Exception:
                # Never record exception messages/tracebacks: they may contain
                # request bodies, API tokens, calendar content or contact data.
                category = "validation" if validating else "unexpected"
            finally:
                await stack.aclose()
            if category is None:
                if self._finish(row, "sent"):
                    stats["sent"] += 1
            else:
                failed = (terminal or row["kind"] in SINGLE_ATTEMPT_KINDS
                          or row["attempts"] >= self.max_attempts)
                self._finish(row, "failed" if failed else "pending", category, delay)
                stats["failed" if failed else "retry"] += 1
                logger.warning("Notification delivery outcome: %s.", category)
                if category == "rate_limit":
                    break
        return stats

    def summary(self):
        with self.db.get_session() as session:
            counts = dict(session.execute(select(NotificationOutbox.status, func.count()).group_by(
                NotificationOutbox.status,
            )).all())
        return {status: counts.get(status, 0) for status in STATUSES}

    def list_failed(self, limit=10):
        with self.db.get_session() as session:
            rows = session.execute(select(
                NotificationOutbox.kind, NotificationOutbox.recipient_id, NotificationOutbox.attempts,
                NotificationOutbox.error_category, NotificationOutbox.updated_at,
            ).where(
                NotificationOutbox.status == "failed",
            ).order_by(NotificationOutbox.updated_at.desc()).limit(max(0, min(int(limit), 100)))).mappings()
            return [dict(row) for row in rows]

    def suppress_subject(self, subject_id, *, session=None):
        """Delete private bodies atomically with profile deletion, keep dedupe."""
        with self._session(session) as db_session:
            result = db_session.execute(update(NotificationOutbox).where(or_(
                NotificationOutbox.subject_id == subject_id, NotificationOutbox.recipient_id == subject_id,
            )).values(status="suppressed", text="", markup_json=None, lease_token=None,
                      lease_until=None, updated_at=int(self.clock()), error_category="subject_deleted"))
            return result.rowcount

    def cleanup(self, *, retention_days=30, limit=1000):
        """Scrub old terminal bodies; retain their keys indefinitely for dedupe."""
        cutoff = int(self.clock()) - max(30, int(retention_days)) * 86400
        with self._session() as session:
            keys = session.execute(select(NotificationOutbox.key).where(
                NotificationOutbox.status.in_(TERMINAL), NotificationOutbox.updated_at <= cutoff,
                or_(NotificationOutbox.text != "", NotificationOutbox.markup_json.is_not(None)),
            ).order_by(NotificationOutbox.updated_at).limit(max(0, min(int(limit), 10000)))).scalars().all()
            if not keys:
                return 0
            return session.execute(update(NotificationOutbox).where(
                NotificationOutbox.key.in_(keys), NotificationOutbox.status.in_(TERMINAL),
            ).values(text="", markup_json=None)).rowcount
