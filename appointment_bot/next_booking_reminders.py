"""One gentle follow-up per ended meeting. Calendar is read-only and authoritative.

The existing meeting ledger supplies stable identities; the outbox supplies
durable deduplication. Never identify an Alter client by name or title.
"""

import asyncio
import datetime as dt
import re
import time
from contextlib import asynccontextmanager

from sqlalchemy import select, update
from sqlalchemy.orm import aliased
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup

from . import google_calendar_gateway as calendar, meeting_history as history
from .attendance import _occurrence
from .client_timezones import parse_saved_timezone, timezone_for
from .config import settings
from .database_models import (
    BlockedUser, Client, MeetingHistoryChange, MeetingHistoryProfile, MeetingRecord,
    NotificationOutbox, RecurringBooking, RecurringPause,
)
from .notifications import NotificationDeferred
from .repositories import DatabaseOperationError, pending_operation_chat_ids

KIND = "next_booking"
DELAYS = {12: "Через 12 часов", 24: "Через 1 день", 48: "Через 2 дня", 72: "Через 3 дня", 168: "Через неделю"}
EXPIRY = 2 * 86400
SCAN_LIMIT = 50
TEXT = (
    "📅 Запись на следующую встречу\n\n"
    "Следующая сессия ещё не назначена. Запишитесь разово или настройте регулярные встречи.\n\n"
    "Время и отключение — в «Мои настройки» → «Напоминания»."
)


def delay_label(hours):
    return "выключено" if hours is None else DELAYS.get(hours, "настройка не распознана")


def read_preference(db, chat_id):
    with db.get_session() as session:
        row = session.query(Client.next_booking_hours, MeetingHistoryProfile.generation).join(
            MeetingHistoryProfile, Client.chat_id == MeetingHistoryProfile.chat_id,
        ).filter(Client.chat_id == chat_id).one_or_none()
        return tuple(row) if row else None


def set_preference(db, chat_id, hours, *, expected_profile, expected_hours, now=None):
    """Compare-and-set: stale screens cannot undo another setting or a new profile."""
    if hours is not None and (type(hours) is not int or hours not in DELAYS):
        raise ValueError("Выберите один из предложенных сроков.")
    if db is None:
        raise DatabaseOperationError("Не удалось сохранить настройку.")
    now = int(time.time() if now is None else now)
    with db.get_session() as session, session.begin():
        values = {"next_booking_hours": hours}
        if expected_hours is None and hours is not None:
            values["next_booking_since"] = now  # Re-enabling never replays old meetings.
        result = session.execute(update(Client).where(
            Client.chat_id == chat_id, Client.next_booking_hours == expected_hours,
            select(MeetingHistoryProfile.chat_id).where(
                MeetingHistoryProfile.chat_id == chat_id,
                MeetingHistoryProfile.generation == expected_profile,
            ).exists(),
        ).values(**values))
        if not result.rowcount:
            return False
        if hours is None:
            session.execute(update(NotificationOutbox).where(
                NotificationOutbox.kind == KIND, NotificationOutbox.recipient_id == chat_id,
                NotificationOutbox.status.in_(("pending", "sending")),
            ).values(status="suppressed", text="", markup_json=None, lease_until=None,
                     lease_token=None, updated_at=now, error_category="preference_disabled"))
        return True


def _key(meeting_id):
    return f"{KIND}:{meeting_id}"


def _keyboard():
    return InlineKeyboardMarkup([
        [Button("📅 Обычная запись", callback_data="next_booking:book")],
        [Button("🔄 Регулярная запись", callback_data="next_booking:regular")],
        [Button("⚙️ Мои настройки", callback_data="next_booking:settings")],
    ])


def quiet_delay(now, zone):
    """Check actual local time, not a cached UTC offset (including DST changes)."""
    local = dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(timezone_for(zone))
    if 9 <= local.hour < 21:
        return 0
    # Re-evaluate at most hourly: no nonexistent/ambiguous wall time arithmetic.
    return 3600


class NextBookingReminderService:
    def __init__(self, db, booking_service, notifications, *, clock=time.time):
        self.db, self.booking_service, self.notifications = db, booking_service, notifications
        self.clock = clock
        self._scan_lock = asyncio.Lock()
        self._cursor = ""
        notifications.register_validator(KIND, self.validate)
        notifications.register_delivery_guard(KIND, self.delivery_guard)

    @asynccontextmanager
    async def delivery_guard(self, row):
        lock = self.booking_service._get_user_operation_lock(row["recipient_id"])
        if lock.locked():
            raise NotificationDeferred(60)
        # Held through validation AND Telegram send, so bot booking cannot race it.
        async with lock:
            yield

    def _query(self, session, now):
        newer = aliased(MeetingRecord)
        # Read only reminder evidence, once per batch or validation snapshot.
        # The scan never awaits I/O between reading these rows and enqueueing.
        return session.query(
            MeetingRecord.meeting_id, MeetingRecord.chat_id, MeetingRecord.event_id,
            MeetingRecord.start_iso, MeetingRecord.end_iso, MeetingRecord.identity,
            Client.next_booking_hours, Client.next_booking_since, Client.timezone_name,
            MeetingHistoryProfile.created_at.label("profile_created_at"),
            MeetingHistoryProfile.generation.label("profile_generation"),
            RecurringPause.chat_id.label("pause_chat_id"),
            RecurringPause.phase.label("pause_phase"),
            RecurringPause.resume_on.label("pause_resume_on"),
        ).select_from(MeetingRecord).join(Client, Client.chat_id == MeetingRecord.chat_id).join(
            MeetingHistoryProfile, MeetingHistoryProfile.chat_id == Client.chat_id,
        ).outerjoin(
            RecurringPause, RecurringPause.chat_id == Client.chat_id,
        ).filter(
            MeetingRecord.calendar_key == settings.CALENDAR_ID, MeetingRecord.state == "scheduled",
            MeetingRecord.end_iso <= history._iso(dt.datetime.fromtimestamp(now, dt.timezone.utc)),
            MeetingRecord.end_iso >= history._iso(dt.datetime.fromtimestamp(now - (max(DELAYS) * 3600 + EXPIRY), dt.timezone.utc)),
            Client.next_booking_hours.in_(tuple(DELAYS)), Client.next_booking_since > 0,
            ~Client.chat_id.in_(select(BlockedUser.chat_id)),
            ~Client.chat_id.in_(select(RecurringBooking.chat_id)),
            ~Client.chat_id.in_(pending_operation_chat_ids()),
            ~Client.chat_id.in_(select(MeetingHistoryChange.chat_id).where(MeetingHistoryChange.phase == "pending")),
            ~history._attendance_match(),
            # Do not fall back to an earlier session after a newer no-show or an
            # uncertain meeting, or while a next appointment is known locally.
            ~select(newer.meeting_id).where(
                newer.chat_id == MeetingRecord.chat_id, newer.calendar_key == MeetingRecord.calendar_key,
                newer.state != "cancelled",
                ((newer.start_iso > MeetingRecord.start_iso) |
                 ((newer.start_iso == MeetingRecord.start_iso) & (newer.meeting_id > MeetingRecord.meeting_id))),
            ).exists(),
        )

    def _snapshot(self, session, meeting_id, now):
        row = self._query(session, now).filter(MeetingRecord.meeting_id == meeting_id).first()
        return self._snapshot_from_row(row, now)

    @staticmethod
    def _snapshot_from_row(row, now):
        if row is None:
            return None
        try:
            end = history._date(row.end_iso).timestamp()
        except (history.HistoryUnavailable, ValueError, OverflowError):
            return None
        if end < row.next_booking_since or end < row.profile_created_at:
            return None
        if row.pause_chat_id is not None:
            try:
                today = dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(timezone_for(settings.DEFAULT_TIMEZONE_STR)).date()
                if row.pause_phase == "releasing" or dt.date.fromisoformat(row.pause_resume_on) > today:
                    return None
            except (TypeError, ValueError):
                return None
        zone = parse_saved_timezone(row.timezone_name)
        if zone is None:
            return None  # Invalid preferences are not permission to send at night.
        due = end + row.next_booking_hours * 3600
        if now > due + EXPIRY:
            return None
        return dict(meeting_id=row.meeting_id, chat_id=row.chat_id, event_id=row.event_id,
                    start=row.start_iso, end=row.end_iso, identity=row.identity,
                    due=due, zone=zone, cutoff=row.next_booking_since,
                    profile=row.profile_generation)

    async def scan(self):
        """Bounded database-only candidate scan; Calendar is read only on delivery."""
        if self._scan_lock.locked():
            return 0
        async with self._scan_lock:
            now, count = int(self.clock()), 0
            with self.db.get_session() as session, session.begin():
                query = self._query(session, now).filter(~select(NotificationOutbox.key).where(
                    NotificationOutbox.key == KIND + ":" + MeetingRecord.meeting_id,
                ).exists())
                rows = query.filter(MeetingRecord.meeting_id > self._cursor).order_by(MeetingRecord.meeting_id).limit(SCAN_LIMIT).all()
                if not rows and self._cursor:
                    rows = query.order_by(MeetingRecord.meeting_id).limit(SCAN_LIMIT).all()
                self._cursor = rows[-1].meeting_id if rows else ""
                for row in rows:
                    snapshot = self._snapshot_from_row(row, now)
                    if snapshot is None or snapshot["due"] > now or quiet_delay(now, snapshot["zone"]):
                        continue
                    self.notifications.enqueue(_key(row.meeting_id), row.chat_id, TEXT,
                                               subject_id=row.chat_id, session=session, reply_markup=_keyboard())
                    count += 1
            return count

    async def validate(self, notification):
        match = re.fullmatch(r"next_booking:([0-9a-f]{32})", notification["key"])
        if match is None:
            return False
        now = int(self.clock())
        with self.db.get_session() as session:
            before = self._snapshot(session, match[1], now)
        if (before is None or before["chat_id"] != notification["recipient_id"]
                or notification["subject_id"] != before["chat_id"]):
            return False
        if before["due"] > now or quiet_delay(now, before["zone"]):
            raise NotificationDeferred(max(60, before["due"] - now, quiet_delay(now, before["zone"])))
        # No 31-day upper limit: a booking months away is still a next booking.
        # timeMin selects by END, so it includes this source and later sessions.
        events = await asyncio.wait_for(calendar.list_events({
            "timeMin": before["start"], "singleEvents": True, "showDeleted": False,
            "orderBy": "startTime", "maxResults": 250,
            "privateExtendedProperty": f"telegram_chat_id={before['chat_id']}",
            "fields": "nextPageToken,items(id,summary,status,start,end,extendedProperties(private))",
        }, operation="проверка следующей записи", max_pages=20), timeout=20)
        if not isinstance(events, list):
            raise RuntimeError("Calendar did not return a complete event list")
        source = False
        for event in events:
            if not isinstance(event, dict):
                raise RuntimeError("Invalid Calendar event")
            if event.get("status") == "cancelled":
                continue
            # An unexpected / malformed item in the owned query is uncertainty,
            # not evidence that the client has no future appointment.
            occurrence = _occurrence(event)
            if occurrence is None or occurrence[4] != before["chat_id"]:
                return False
            start, end, identity, _, _ = occurrence
            if (event.get("id"), start, end, identity) == (
                    before["event_id"], before["start"], before["end"], before["identity"]):
                source = True
            elif end > before["end"]:
                return False
        if not source:
            return False
        # Preferences, blocks, no-shows and profile epochs may change during I/O.
        now = int(self.clock())
        with self.db.get_session() as session:
            after = self._snapshot(session, match[1], now)
        if after is None or any(after[key] != before[key] for key in before if key not in ("due", "zone")):
            return False
        if after["due"] > now or quiet_delay(now, after["zone"]):
            raise NotificationDeferred(max(60, after["due"] - now, quiet_delay(now, after["zone"])))
        return True
