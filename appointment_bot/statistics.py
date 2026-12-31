"""Bounded, read-only statistics. Calendar appointments are not attendance records."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from .calendar_event_types import appointment_source, event_interval
from .config import settings
from .database_models import BlockedUser, Client, RecurringBooking
from .google_calendar_client import CalendarServiceError
from .google_calendar_gateway import list_events
from .repositories import DatabaseOperationError

WINDOW_DAYS = 30
CALENDAR_TIMEOUT_SECONDS = 20
CALENDAR_MAX_PAGES = 20


def excluded_statistics_chat_ids() -> frozenset[int]:
    """Explicit test accounts only; admin rights and names do not define tests."""
    return frozenset(settings.STATISTICS_EXCLUDED_CHAT_IDS)


def _event_owner(event) -> int | None:
    properties = event.get("extendedProperties")
    private = properties.get("private") if isinstance(properties, dict) else None
    owner = private.get("telegram_chat_id") if isinstance(private, dict) else None
    if isinstance(owner, bool) or not isinstance(owner, (str, int)):
        return None
    if isinstance(owner, str) and not (owner.isascii() and owner.isdigit() and 1 <= len(owner) <= 19):
        return None
    normalized = int(owner)
    return normalized if 0 < normalized < 2**63 else None


def is_excluded_statistics_event(event, excluded_ids: frozenset[int]) -> bool:
    """Read-only analytics filter, never a Calendar availability/ownership rule."""
    return bool(excluded_ids and isinstance(event, dict)
                and appointment_source(event.get("summary")) == "bot"
                and _event_owner(event) in excluded_ids)


@dataclass(frozen=True)
class ClientSnapshot:
    reminder_hours: int | float | None
    recurring_day: int | None
    recurring_time: str | None
    interval_weeks: int = 1
    anchor_date: str | None = None
    second_day_of_week: int | None = None
    second_time: str | None = None
    second_reminder_hours: int | float | None = None

    @property
    def recurring_rule(self):
        return {"day_of_week": self.recurring_day, "time": self.recurring_time,
                "interval_weeks": self.interval_weeks, "anchor_date": self.anchor_date,
                "second_day_of_week": self.second_day_of_week, "second_time": self.second_time}


@dataclass(frozen=True)
class TherapistSnapshot:
    profiles: int
    blocked_ids: int
    active_rules: int


def client_snapshot(db, chat_id: int) -> ClientSnapshot | None:
    try:
        with db.get_session() as session:
            row = session.query(
                Client.reminder_hours, RecurringBooking.day_of_week, RecurringBooking.time,
                RecurringBooking.interval_weeks, RecurringBooking.anchor_date,
                RecurringBooking.second_day_of_week, RecurringBooking.second_time,
                Client.second_reminder_hours,
            ).outerjoin(
                RecurringBooking, RecurringBooking.chat_id == Client.chat_id,
            ).filter(Client.chat_id == chat_id).first()
            return ClientSnapshot(*row[:3], row[3] or 1, *row[4:]) if row is not None else None
    except SQLAlchemyError:
        raise DatabaseOperationError("Не удалось прочитать настройки профиля.") from None


def therapist_snapshot(db) -> TherapistSnapshot:
    excluded_ids = excluded_statistics_chat_ids()
    try:
        with db.get_session() as session:
            profiles = select(func.count(Client.chat_id)).where(
                ~Client.chat_id.in_(excluded_ids),
            ).scalar_subquery()
            blocked = select(func.count(BlockedUser.chat_id)).where(
                ~BlockedUser.chat_id.in_(excluded_ids),
            ).scalar_subquery()
            rules = select(func.count(RecurringBooking.id)).join(
                Client, Client.chat_id == RecurringBooking.chat_id,
            ).where(~RecurringBooking.chat_id.in_(select(BlockedUser.chat_id)),
                    ~RecurringBooking.chat_id.in_(excluded_ids)).scalar_subquery()
            # One statement keeps the independent counters in the same snapshot
            # without multiplying rows through joins between their source tables.
            return TherapistSnapshot(*session.execute(select(profiles, blocked, rules)).one())
    except SQLAlchemyError:
        raise DatabaseOperationError("Не удалось прочитать показатели базы.") from None


@dataclass(frozen=True)
class PeriodTotals:
    count: int
    seconds: float
    bot: int
    alter: int


@dataclass(frozen=True)
class CalendarStatistics:
    past: PeriodTotals
    upcoming: PeriodTotals
    week: PeriodTotals
    ongoing: int
    next_start: datetime | None
    skipped: int
    no_shows: PeriodTotals = PeriodTotals(0, 0.0, 0, 0)


def _totals(appointments) -> PeriodTotals:
    return PeriodTotals(
        len(appointments), sum((end - start).total_seconds() for start, end, _ in appointments),
        sum(source == "bot" for _, _, source in appointments),
        sum(source == "alter" for _, _, source in appointments),
    )


def summarize_calendar(events: list[dict], now: datetime, *, chat_id: int | None = None,
                       no_show_ids: frozenset[str] = frozenset(),
                       excluded_ids: frozenset[int] = frozenset()) -> CalendarStatistics:
    """Use start-based half-open windows and recheck private ownership for clients."""
    if now.tzinfo is None:
        raise ValueError("Для статистики требуется время с часовым поясом.")
    lower, upper = now - timedelta(days=WINDOW_DAYS), now + timedelta(days=WINDOW_DAYS)
    past, upcoming, week, no_shows = [], [], [], []
    seen = set()
    skipped = ongoing = 0
    for event in events:
        if not isinstance(event, dict) or event.get("status") == "cancelled":
            continue
        source = appointment_source(event.get("summary"))
        if not source:
            continue
        if chat_id is None and is_excluded_statistics_event(event, excluded_ids):
            continue
        if chat_id is not None and (source != "bot" or _event_owner(event) != chat_id):
            continue
        event_id = event.get("id")
        interval = event_interval(event.get("start"), event.get("end"))
        if not event_id or interval is None:
            skipped += 1
            continue
        if event_id in seen:
            continue
        seen.add(event_id)
        start, end = interval
        if not lower <= start < upper:
            continue
        item = (start, end, source)
        if end <= now:
            (no_shows if event_id in no_show_ids else past).append(item)
        elif start < now:
            ongoing += 1
        else:
            upcoming.append(item)
            if start < now + timedelta(days=7):
                week.append(item)
    return CalendarStatistics(
        _totals(past), _totals(upcoming), _totals(week), ongoing,
        min((start for start, _, _ in upcoming), default=None), skipped, _totals(no_shows),
    )


async def calendar_statistics(now: datetime, *, chat_id: int | None = None, db=None) -> CalendarStatistics:
    """One bounded calendar scan, paginated by the gateway; never load descriptions."""
    excluded_ids = excluded_statistics_chat_ids() if chat_id is None else frozenset()
    params = {
        "timeMin": (now - timedelta(days=WINDOW_DAYS)).isoformat(),
        "timeMax": (now + timedelta(days=WINDOW_DAYS)).isoformat(),
        "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
        "fields": "nextPageToken,items(id,summary,status,start,end" +
                  (",extendedProperties)" if chat_id is not None or db is not None or excluded_ids else ")"),
    }
    if chat_id is not None:
        params["privateExtendedProperty"] = f"telegram_chat_id={chat_id}"
    try:
        events = await asyncio.wait_for(
            list_events(params, operation="получение статистики записей", max_pages=CALENDAR_MAX_PAGES),
            timeout=CALENDAR_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise CalendarServiceError("Не удалось полностью загрузить статистику записей. Попробуйте позже.") from None
    no_show_ids = frozenset()
    if db is not None:
        from .attendance import marked_occurrences
        no_show_ids = marked_occurrences(db, events, now=now)
    return summarize_calendar(events, now, chat_id=chat_id, no_show_ids=no_show_ids,
                              excluded_ids=excluded_ids)


def format_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes:02d} мин"
