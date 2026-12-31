"""Voluntary availability alerts. This module never writes to Calendar."""

import asyncio
import datetime as dt
import hashlib
import json
import time
import uuid
from types import SimpleNamespace

from sqlalchemy import or_, select, update
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from . import google_calendar_services as calendar
from .booking_presentation import booking_timezone_label
from .calendar_event_types import event_interval
from .config import BOOKING_LEAD_TIME_HOURS, DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD, settings
from .database_models import (
    BlockedUser, Client, NotificationOutbox, PendingReschedule, PendingRecurringOperation, RecurringBooking, RecurringBookingSkip, RecurringPause,
    WaitlistOffer, WaitlistSubscription,
)
from .recurring_pauses import pause_matches
from .recurrence import matches_occurrence, rule_from_snapshot, rule_snapshot
from .repositories import pending_operation_chat_ids
from .therapist_absences import unavailable_intervals


WAITLIST_TTL_SECONDS = 30 * 86400
ALERT_INTERVAL_SECONDS = 3600
SCAN_BATCH_SIZE = 100


class WaitlistService:
    def __init__(self, db, booking_service, notifications, clock=time.time):
        self.db = db
        self.booking_service = booking_service
        self.notifications = notifications
        self.clock = clock
        self._scan_lock = asyncio.Lock()
        self._scan_cursor = 0

    @staticmethod
    def _snapshot(row):
        if row is None:
            return None
        result = {column.name: getattr(row, column.name) for column in WaitlistSubscription.__table__.columns}
        result["weekdays"] = tuple(day for day in range(7) if row.weekdays_mask & (1 << day))
        return result

    def get(self, chat_id):
        with self.db.get_session() as session:
            row = session.get(WaitlistSubscription, chat_id)
            return self._snapshot(row) if row and row.expires_at > self.clock() else None

    def _clear_offers(self, session, chat_id):
        session.execute(update(NotificationOutbox).where(
            NotificationOutbox.kind == "waitlist", NotificationOutbox.recipient_id == chat_id,
            NotificationOutbox.status.in_(("pending", "sending")),
        ).values(status="suppressed", text="", markup_json=None, lease_until=None,
                 lease_token=None, updated_at=int(self.clock()), error_category="waitlist_disabled"))
        session.execute(update(NotificationOutbox).where(
            NotificationOutbox.kind == "waitlist", NotificationOutbox.recipient_id == chat_id,
            NotificationOutbox.status.in_(("sent", "failed", "suppressed")),
        ).values(text="", markup_json=None))
        session.query(WaitlistOffer).filter_by(chat_id=chat_id).delete(synchronize_session=False)

    def subscribe(self, chat_id, weekdays, start_minute, end_minute):
        try:
            days = set(weekdays)
        except TypeError as error:
            raise ValueError("Выберите хотя бы один день недели.") from error
        if not days or any(type(day) is not int or not 0 <= day <= 6 for day in days):
            raise ValueError("Выберите хотя бы один день недели.")
        if (type(start_minute) is not int or type(end_minute) is not int
                or not 0 <= start_minute < end_minute <= 1440):
            raise ValueError("Укажите начало и конец диапазона в пределах одного дня.")
        with self.db.get_session() as session:
            with session.begin():
                if session.get(Client, chat_id) is None or session.get(BlockedUser, chat_id) is not None:
                    raise ValueError("Лист ожидания доступен только действующему профилю.")
                self._clear_offers(session, chat_id)
                row = session.get(WaitlistSubscription, chat_id)
                if row is None:
                    row = WaitlistSubscription(chat_id=chat_id)
                    session.add(row)
                row.generation = uuid.uuid4().hex
                row.weekdays_mask = sum(1 << day for day in days)
                row.start_minute, row.end_minute = start_minute, end_minute
                row.expires_at = int(self.clock()) + WAITLIST_TTL_SECONDS
                row.last_alert_at = None
                session.flush()
                result = self._snapshot(row)
        return result

    def disable(self, chat_id, generation=None):
        with self.db.get_session() as session:
            with session.begin():
                row = session.get(WaitlistSubscription, chat_id)
                if row is None or (generation is not None and row.generation != generation):
                    return False
                self._clear_offers(session, chat_id)
                session.delete(row)
                return True

    def _expire(self):
        with self.db.get_session() as session:
            with session.begin():
                rows = session.query(WaitlistSubscription).filter(
                    WaitlistSubscription.expires_at <= int(self.clock()),
                ).limit(SCAN_BATCH_SIZE).all()
                for row in rows:
                    self._clear_offers(session, row.chat_id)
                    session.delete(row)

    def _candidates(self):
        now = int(self.clock())
        with self.db.get_session() as session:
            query = session.query(WaitlistSubscription).join(
                Client, Client.chat_id == WaitlistSubscription.chat_id,
            ).filter(
                WaitlistSubscription.expires_at > now,
                or_(WaitlistSubscription.last_alert_at.is_(None),
                    WaitlistSubscription.last_alert_at <= now - ALERT_INTERVAL_SECONDS),
                ~WaitlistSubscription.chat_id.in_(select(BlockedUser.chat_id)),
                ~WaitlistSubscription.chat_id.in_(pending_operation_chat_ids()),
                ~WaitlistSubscription.chat_id.in_(select(NotificationOutbox.recipient_id).where(
                    NotificationOutbox.kind == "waitlist",
                    NotificationOutbox.status.in_(("pending", "sending")),
                )),
            )
            rows = query.filter(WaitlistSubscription.chat_id > self._scan_cursor).order_by(
                WaitlistSubscription.chat_id,
            ).limit(SCAN_BATCH_SIZE).all()
            if not rows and self._scan_cursor:
                rows = query.order_by(WaitlistSubscription.chat_id).limit(SCAN_BATCH_SIZE).all()
            self._scan_cursor = rows[-1].chat_id if rows else 0
            return [self._snapshot(row) for row in rows]

    @staticmethod
    def _constraints(session, *, first_day=None, last_day=None):
        """Snapshot rules, cancelled dates and pauses; malformed transfer blocks all."""
        rules = session.query(RecurringBooking, RecurringPause).outerjoin(
            RecurringPause, RecurringPause.chat_id == RecurringBooking.chat_id,
        ).join(
            Client, Client.chat_id == RecurringBooking.chat_id,
        ).filter(~RecurringBooking.chat_id.in_(select(BlockedUser.chat_id))).all()
        skipped_dates = {}
        if rules:
            skip_query = session.query(
                RecurringBookingSkip.subscription_id, RecurringBookingSkip.target_date,
            ).join(RecurringBooking, RecurringBooking.id == RecurringBookingSkip.subscription_id)
            if first_day is not None:
                skip_query = skip_query.filter(RecurringBookingSkip.target_date >= first_day.isoformat())
            if last_day is not None:
                skip_query = skip_query.filter(RecurringBookingSkip.target_date <= last_day.isoformat())
            for rule_id, day in skip_query:
                skipped_dates.setdefault(rule_id, set()).add(day)
        reserved = []
        for rule, pause in rules:
            try:
                current_rule = SimpleNamespace(chat_id=rule.chat_id, **rule_from_snapshot(rule_snapshot(rule)))
                current_rule.skipped_dates = frozenset(skipped_dates.get(rule.id, ()))
                pause_snapshot = None if pause is None else SimpleNamespace(**{
                    name: getattr(pause, name) for name in (
                        "chat_id", "rule_id", "rule_day", "rule_time", "from_on", "resume_on", "phase", "payload",
                    )
                })
                if pause_snapshot is not None:
                    try:
                        first = dt.date.fromisoformat(pause_snapshot.from_on)
                        resume = dt.date.fromisoformat(pause_snapshot.resume_on)
                        if first >= resume:
                            pause_snapshot = None
                    except (ValueError, TypeError):
                        # Core scheduling suppresses creation on corrupt pause
                        # dates. That is not permission to offer its time away.
                        pause_snapshot = None
                reserved.append((current_rule, pause_snapshot))
            except (ValueError, TypeError):
                return None
        intervals = unavailable_intervals(session)
        for (payload,) in session.query(PendingReschedule.payload):
            try:
                data = json.loads(payload)
                for key in ("source", "free_target"):
                    event = data[key]
                    interval = event_interval(event["start"], event["end"])
                    if interval is None:
                        return None
                    intervals.append(interval)
            except (ValueError, TypeError, KeyError):
                return None
        for (payload,) in session.query(PendingRecurringOperation.payload):
            try:
                data = json.loads(payload)
                reserved_intervals = data["reserved_intervals"]
                if not isinstance(reserved_intervals, list):
                    return None
                for event in reserved_intervals:
                    interval = event_interval(event["start"], event["end"])
                    if interval is None:
                        return None
                    intervals.append(interval)
            except (ValueError, TypeError, KeyError):
                return None
        return reserved, intervals

    @staticmethod
    def _excluded(interval, constraints, chat_id=None):
        reserved, transfers = constraints
        start, end = interval
        for rule, pause in reserved:
            if matches_occurrence(rule, start.date(), start.strftime("%H:%M")):
                # A cancelled occurrence or matching pause releases this rule's
                # reservation for others, without nudging its owner back in.
                # Keep every owner: another unpaused rule may reserve this slot.
                if rule.chat_id == chat_id or (
                    start.date().isoformat() not in rule.skipped_dates
                    and not pause_matches(pause, rule, start.date())
                ):
                    return True
        return any(first < end and start < last for first, last in transfers)

    def _fits(self, subscription, interval):
        if interval is None:
            return False
        start, end = interval
        now = dt.datetime.fromtimestamp(self.clock(), DEFAULT_TIMEZONE)
        if (start < now + dt.timedelta(hours=BOOKING_LEAD_TIME_HOURS)
                or not 0 <= (start.date() - now.date()).days < MAX_MANUAL_BOOKING_DAYS_AHEAD
                or not subscription["weekdays_mask"] & (1 << start.weekday())):
            return False
        midnight = dt.datetime.combine(start.date(), dt.time.min)
        window_start = DEFAULT_TIMEZONE.localize(midnight + dt.timedelta(minutes=subscription["start_minute"]))
        window_end = DEFAULT_TIMEZONE.localize(midnight + dt.timedelta(minutes=subscription["end_minute"]))
        return window_start <= start and end <= window_end

    def _locally_allowed(self, session, chat_id, generation, interval, *, constraints=None):
        current = session.query(WaitlistSubscription).join(
            Client, Client.chat_id == WaitlistSubscription.chat_id,
        ).filter(
            WaitlistSubscription.chat_id == chat_id,
            WaitlistSubscription.generation == generation,
            WaitlistSubscription.expires_at > self.clock(),
            ~WaitlistSubscription.chat_id.in_(select(BlockedUser.chat_id)),
            ~WaitlistSubscription.chat_id.in_(pending_operation_chat_ids()),
        ).first()
        if current is None or not self._fits(self._snapshot(current), interval):
            return False
        if constraints is None:
            constraints = self._constraints(session, first_day=interval[0].date(), last_day=interval[0].date())
        if constraints is None:
            return False
        return not self._excluded(interval, constraints, chat_id)

    @staticmethod
    def _normalized(interval):
        return tuple(value.astimezone(dt.timezone.utc).isoformat() for value in interval)

    @classmethod
    def _offer_key(cls, generation, event_id, interval):
        values = (generation, event_id, *cls._normalized(interval))
        return "waitlist:" + hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()

    def _enqueue_offer(self, session, subscription, slot, interval, constraints):
        """Enqueue in the scan's synchronous transaction, never across an await."""
        chat_id, generation = subscription["chat_id"], subscription["generation"]
        key = self._offer_key(generation, slot["event_id"], interval)
        now = int(self.clock())
        if not self._locally_allowed(session, chat_id, generation, interval, constraints=constraints):
            return False
        row = session.get(WaitlistSubscription, chat_id)
        if (row.last_alert_at is not None and row.last_alert_at > now - ALERT_INTERVAL_SECONDS
                or session.get(NotificationOutbox, key) is not None):
            return False
        # Reserve the hourly allowance in the same transaction as the
        # offer and outbox insertion; two scanners cannot both enqueue.
        changed = session.execute(update(WaitlistSubscription).where(
            WaitlistSubscription.chat_id == chat_id, WaitlistSubscription.generation == generation,
            or_(WaitlistSubscription.last_alert_at.is_(None),
                WaitlistSubscription.last_alert_at <= now - ALERT_INTERVAL_SECONDS),
        ).values(last_alert_at=now)).rowcount
        if not changed:
            return False
        first, last = self._normalized(interval)
        session.add(WaitlistOffer(notification_key=key, chat_id=chat_id, generation=generation,
                                  event_id=slot["event_id"], start_iso=first, end_iso=last))
        text = (f"🔔 Появилось подходящее свободное время: {interval[0].strftime('%d.%m.%Y в %H:%M')}"
                f"–{interval[1].strftime('%H:%M')}.\n{booking_timezone_label()}\n\n"
                "Откройте расписание, чтобы проверить доступность и подтвердить запись. "
                "Это уведомление не бронирует время.")
        self.notifications.enqueue(
            key, chat_id, text, subject_id=chat_id, session=session,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "Посмотреть свободное время", callback_data="waitlist:book",
            )]]),
        )
        return True

    async def scan(self):
        """Two batched Calendar reads, then bounded local matching and enqueue."""
        async with self._scan_lock:
            self._expire()
            subscriptions = self._candidates()
            result = dict(checked=len(subscriptions), enqueued=0)
            if not subscriptions:
                return result
            today = dt.datetime.fromtimestamp(self.clock(), DEFAULT_TIMEZONE).date()
            last_day = today + dt.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)
            with self.db.get_session() as session:
                constraints = self._constraints(session, first_day=today, last_day=last_day)
                if constraints is None:
                    return result
                known_keys = set(session.execute(select(WaitlistOffer.notification_key).where(
                    WaitlistOffer.chat_id.in_([row["chat_id"] for row in subscriptions]),
                )).scalars())
            slots_by_date, appointments = await asyncio.gather(
                calendar.get_free_slots_for_date_range(today, last_day),
                calendar.get_user_appointments_batch([row["chat_id"] for row in subscriptions]),
            )
            eligible = []
            for subscription in subscriptions:
                if not await self.booking_service.check_booking_limit(
                    subscription["chat_id"], active_appointments=appointments.get(subscription["chat_id"], []),
                ):
                    eligible.append(subscription)
            if not eligible:
                return result
            slots = []
            for day_slots in slots_by_date.values():
                for slot in day_slots:
                    interval = event_interval(slot.get("start_obj"), slot.get("end_obj"))
                    if interval is not None and slot.get("event_id") and slot.get("etag"):
                        slots.append((interval, slot))
            slots.sort(key=lambda item: (item[0][0], item[1]["event_id"]))
            if not slots:
                return result
            with self.db.get_session() as session, session.begin():
                # After every await, take one fresh constraint snapshot for the
                # bounded (<=100) synchronous batch. The SQLite writer lock
                # prevents concurrent rule/skip changes until the offers commit;
                # no transaction or cached constraints survives another await.
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                constraints = self._constraints(session, first_day=today, last_day=last_day)
                if constraints is None:
                    return result
                slots = [(interval, slot) for interval, slot in slots if not self._excluded(interval, constraints)]
                for subscription in eligible:
                    for interval, slot in slots:
                        if (self._fits(subscription, interval)
                                and self._offer_key(subscription["generation"], slot["event_id"], interval) not in known_keys
                                and self._enqueue_offer(session, subscription, slot, interval, constraints)):
                            result["enqueued"] += 1
                            break
            return result

    async def validate_offer(self, row):
        """Revalidate immediately before send; Calendar failures remain retryable."""
        with self.db.get_session() as session:
            offer = session.get(WaitlistOffer, row.get("key"))
            if (offer is None or row.get("recipient_id") != offer.chat_id
                    or row.get("subject_id") != offer.chat_id):
                return False
            data = {column.name: getattr(offer, column.name) for column in WaitlistOffer.__table__.columns}
            expected = event_interval({"dateTime": offer.start_iso}, {"dateTime": offer.end_iso})
            if not self._locally_allowed(session, offer.chat_id, offer.generation, expected):
                return False
        event, at_limit = await asyncio.gather(
            calendar.get_event(data["event_id"]),
            self.booking_service.check_booking_limit(data["chat_id"]),
        )
        if not event or at_limit or not isinstance(event, dict):
            return False
        properties = event.get("extendedProperties", {})
        private = properties.get("private", {}) if isinstance(properties, dict) else None
        actual = event_interval(event.get("start"), event.get("end"))
        if (event.get("status") == "cancelled" or not event.get("etag")
                or not isinstance(event.get("summary"), str)
                or event["summary"].strip() != settings.FREE_SLOT_SUMMARY.strip()
                or not isinstance(private, dict) or private.get("telegram_chat_id") or actual != expected):
            return False
        with self.db.get_session() as session:
            # Recheck all local state after the awaited Calendar requests.
            return (session.get(WaitlistOffer, data["notification_key"]) is not None
                    and self._locally_allowed(session, data["chat_id"], data["generation"], actual))
