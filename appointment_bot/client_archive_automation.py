"""Conservative inactivity archive: organization only, never Calendar mutations."""

import asyncio
import calendar as months
import datetime as dt
import secrets

from sqlalchemy import func, select

from . import google_calendar_gateway as calendar
from .calendar_event_types import appointment_source, event_interval
from .config import DEFAULT_TIMEZONE, settings
from .client_archive import ArchiveRejected, _begin_write
from .database_models import (
    AppointmentActivity, Client, ClientArchive, MeetingHistoryChange, MeetingHistoryProfile, MeetingRecord,
    PendingRecurringOperation, PendingReschedule, RecurringBooking, RecurringPause,
)
from .google_calendar_client import CalendarServiceError


BATCH_SIZE = 200


def inactivity_cutoff(now):
    """Two calendar months in Moscow, clamping month-end (not a fixed 60 days)."""
    local = now.astimezone(DEFAULT_TIMEZONE)
    month = local.year * 12 + local.month - 1 - 2
    year, month = divmod(month, 12)
    month += 1
    return DEFAULT_TIMEZONE.localize(dt.datetime(
        year, month, min(local.day, months.monthrange(year, month)[1]),
        local.hour, local.minute, local.second, local.microsecond,
    ))


def _rows(session, cutoff, *, after=0):
    # Only organizational timestamps/IDs: no names, contacts or therapy text.
    activity = select(func.max(AppointmentActivity.created_at)).where(
        AppointmentActivity.chat_id == Client.chat_id,
        AppointmentActivity.action.in_(("booked", "rescheduled")),
    ).scalar_subquery()
    confirmed = select(func.max(MeetingHistoryChange.confirmed_at)).where(
        MeetingHistoryChange.chat_id == Client.chat_id,
        MeetingHistoryChange.phase == "applied",
        MeetingHistoryChange.action.in_(("booked", "rescheduled")),
    ).scalar_subquery()
    guards = [select(model.chat_id).where(model.chat_id == Client.chat_id).exists()
              for model in (RecurringBooking, PendingReschedule, PendingRecurringOperation)]
    guards.extend([
        select(RecurringPause.chat_id).where(RecurringPause.chat_id == Client.chat_id).exists(),
        select(MeetingHistoryChange.chat_id).where(
            MeetingHistoryChange.chat_id == Client.chat_id, MeetingHistoryChange.phase == "pending",
        ).exists(),
        select(MeetingRecord.chat_id).where(
            MeetingRecord.chat_id == Client.chat_id,
            MeetingRecord.state.in_(("pending", "uncertain", "scheduled")),
            # Unknown/pending history isn't evidence of inactivity. A scheduled
            # session recorded locally remains activity even if Calendar lost it.
            (MeetingRecord.state != "scheduled") | (MeetingRecord.end_iso.is_(None))
            | (MeetingRecord.end_iso >= cutoff.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")),
        ).exists(),
    ])
    query = select(
        Client.chat_id, ClientArchive.archived, ClientArchive.version, ClientArchive.updated_at,
        MeetingHistoryProfile.created_at, MeetingHistoryProfile.legacy_import_allowed,
        activity.label("activity"), confirmed.label("confirmed"),
        *[guard.label(f"guard_{index}") for index, guard in enumerate(guards)],
    ).outerjoin(ClientArchive, ClientArchive.chat_id == Client.chat_id).outerjoin(
        MeetingHistoryProfile, MeetingHistoryProfile.chat_id == Client.chat_id,
    ).where(Client.chat_id > after).order_by(Client.chat_id).limit(BATCH_SIZE)
    return session.execute(query).mappings().all()


def _last_activity(row):
    activity = max(row["activity"] or 0, row["confirmed"] or 0)
    # A legacy import epoch is not registration. Prefer actual known activity;
    # unknown old profiles receive a grace period instead of immediate archiving.
    registration = row["created_at"] or 0
    if row["legacy_import_allowed"] and activity:
        registration = 0
    return max(activity, registration, row["updated_at"] or 0)


def _eligible(row, cutoff):
    return (row["archived"] == 0 and row["version"] is not None
            and not any(row[f"guard_{i}"] for i in range(6))
            and _last_activity(row) <= cutoff)


def _protected_clients(events, cutoff):
    if not isinstance(events, list):
        raise CalendarServiceError("Не удалось проверить календарь для автоархива.")
    protected = set()
    for event in events:
        if not isinstance(event, dict):
            raise CalendarServiceError("Не удалось проверить календарь для автоархива.")
        if event.get("status") == "cancelled" or appointment_source(event.get("summary")) != "bot":
            continue
        properties = event.get("extendedProperties")
        private = properties.get("private") if isinstance(properties, dict) else None
        owner = private.get("telegram_chat_id") if isinstance(private, dict) else None
        if not isinstance(owner, str) or not owner.isascii() or not owner.isdecimal():
            continue
        if len(owner) > 19 or not 0 < int(owner) < 2**63:
            continue
        try:
            interval = event_interval(event.get("start"), event.get("end"))
        except (ValueError, OverflowError, OSError, TypeError):
            interval = None
        # No upper horizon; singleEvents=False avoids expanding infinite series.
        # A recurring master or malformed owned event is conservatively protected.
        if event.get("recurrence") or interval is None or interval[1] >= cutoff:
            protected.add(int(owner))
    return protected


class ClientArchiveAutomation:
    def __init__(self, db):
        self.db = db
        self._lock = asyncio.Lock()

    async def scan(self, *, now=None):
        if self._lock.locked():
            return 0
        async with self._lock:
            return await self._scan(now or dt.datetime.now(dt.timezone.utc))

    async def _scan(self, now):
        admin = settings.NOTIFY_USER_ID
        if type(admin) is not int or admin not in settings.ADMIN_IDS or not 0 < admin < 2**63:
            raise ArchiveRejected("Для автоархива нужен назначенный администратор.")
        cutoff = inactivity_cutoff(now)
        timestamp, boundary = int(now.timestamp()), int(cutoff.timestamp())
        calendar_id = settings.CALENDAR_ID
        # One shared, paginated read, without descriptions or per-client requests.
        events = await asyncio.wait_for(calendar.list_events({
            "timeMin": cutoff.isoformat(), "singleEvents": False, "showDeleted": False,
            "fields": "nextPageToken,items(id,status,summary,start,end,recurrence,extendedProperties(private))",
        }, operation="проверка активности для автоархива", max_pages=20), timeout=30)
        protected = _protected_clients(events, cutoff)
        after, archived = 0, 0
        while True:
            with self.db.get_session() as session, session.begin():
                _begin_write(session)
                if calendar_id != settings.CALENDAR_ID or admin != settings.NOTIFY_USER_ID or admin not in settings.ADMIN_IDS:
                    raise ArchiveRejected("Настройки изменились; автоархив отложен.")
                rows = _rows(session, cutoff, after=after)
                if not rows:
                    break
                for row in rows:
                    client_id = row["chat_id"]
                    if client_id in settings.ADMIN_IDS or row["archived"] == 1:
                        continue
                    if row["version"] is None:
                        # Persistent first-observation marker; profile deletion also
                        # removes it. Restarting must not restart an unknown grace period.
                        baseline = _last_activity(row) or timestamp
                        marker = ClientArchive(chat_id=client_id, archived=0, version=secrets.token_hex(16),
                                               updated_at=baseline, updated_by=admin)
                        session.add(marker)
                        session.flush()
                        row = {**row, "archived": 0, "version": marker.version, "updated_at": baseline}
                    if client_id in protected or not _eligible(row, boundary):
                        continue
                    marker = session.get(ClientArchive, client_id)
                    marker.archived, marker.version = 1, secrets.token_hex(16)
                    marker.updated_at, marker.updated_by = timestamp, admin
                    archived += 1
                after = rows[-1]["chat_id"]
            # Short transactions allow bookings/deletions between batches. Their
            # fresh intents/activity are checked again in the next transaction.
            await asyncio.sleep(0)
        return archived
