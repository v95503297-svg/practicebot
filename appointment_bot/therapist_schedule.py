"""Read-only weekly client schedule, with union-based workload and daily gaps."""

import asyncio
import datetime as dt
import unicodedata
from dataclasses import dataclass

from .calendar_event_types import appointment_source, event_interval
from .config import DEFAULT_TIMEZONE
from .google_calendar_client import CalendarServiceError
from .google_calendar_gateway import list_events

CALENDAR_TIMEOUT_SECONDS = 20
CALENDAR_MAX_PAGES = 20


@dataclass(frozen=True)
class Appointment:
    event_id: str
    name: str
    source: str
    start: dt.datetime
    end: dt.datetime
    no_show: bool = False


@dataclass(frozen=True)
class DaySchedule:
    date: dt.date
    appointments: tuple[Appointment, ...]
    busy: tuple[tuple[dt.datetime, dt.datetime], ...]
    gaps: tuple[tuple[dt.datetime, dt.datetime], ...]
    starts: int
    continuations: int
    busy_seconds: float
    gap_seconds: float
    overlapping: bool
    skipped: int = 0


@dataclass(frozen=True)
class WeekSchedule:
    start: dt.date
    days: tuple[DaySchedule, ...]
    count: int
    bot_count: int
    alter_count: int
    busy_seconds: float
    gap_seconds: float
    skipped: int


def monday_for(day: dt.date) -> dt.date:
    if type(day) is not dt.date:
        raise ValueError("Для недели нужна календарная дата.")
    monday = day - dt.timedelta(days=day.weekday())
    if monday > dt.date.max - dt.timedelta(days=7):
        raise ValueError("Эта неделя выходит за пределы календаря.")
    return monday


def midnight(day: dt.date) -> dt.datetime:
    return DEFAULT_TIMEZONE.localize(dt.datetime.combine(day, dt.time.min))


def client_name(summary: str, source: str) -> str:
    # Keep the existing day-view naming convention, but never propagate control
    # characters/newlines from an externally edited Calendar title.
    text = " ".join("".join(
        char if not unicodedata.category(char).startswith("C") else " " for char in summary
    ).split())
    if source == "alter":
        return text.split(":", 1)[1].strip() or "Без имени"
    _, opening, rest = text.partition("(")
    name, closing, _ = rest.partition(")")
    return (name.strip() if opening and closing else text) or "Без имени"


def merge_intervals(intervals):
    """Adjacent/overlapping periods become one block; never double-count time."""
    blocks = []
    for start, end in sorted(intervals):
        if blocks and start <= blocks[-1][1]:
            blocks[-1] = (blocks[-1][0], max(end, blocks[-1][1]))
        else:
            blocks.append((start, end))
    return tuple(blocks)


def _week_appointments(events, first, *, no_show_ids=frozenset()):
    """Normalize once; day and week views keep identical validation/deduping."""
    lower, upper = midnight(first), midnight(first + dt.timedelta(days=7))
    appointments, seen, skipped = [], set(), 0
    for event in events:
        if not isinstance(event, dict) or event.get("status") == "cancelled":
            continue
        source = appointment_source(event.get("summary"))
        if source is None:
            continue
        event_id = event.get("id")
        interval = event_interval(event.get("start"), event.get("end"))
        if not isinstance(event_id, str) or not event_id or interval is None:
            skipped += 1
            continue
        start, end = interval
        if event_id in seen or end <= lower or start >= upper:
            continue
        seen.add(event_id)
        appointments.append(Appointment(event_id, client_name(event["summary"], source), source, start, end,
                                        event_id in no_show_ids))
    appointments.sort(key=lambda item: (item.start, item.end, item.event_id))
    return appointments, skipped


def _day_schedule(appointments, day, *, skipped=0) -> DaySchedule:
    beginning, ending = midnight(day), midnight(day + dt.timedelta(days=1))
    daily = tuple(item for item in appointments if item.start < ending and item.end > beginning)
    intervals = [(max(item.start, beginning), min(item.end, ending)) for item in daily]
    blocks = merge_intervals(intervals)
    gaps = tuple((before[1], after[0]) for before, after in zip(blocks, blocks[1:]))
    busy_seconds = sum((end - start).total_seconds() for start, end in blocks)
    return DaySchedule(
        day, daily, blocks, gaps,
        sum(item.start >= beginning for item in daily), sum(item.start < beginning for item in daily),
        busy_seconds, sum((end - start).total_seconds() for start, end in gaps),
        sum((end - start).total_seconds() for start, end in intervals) > busy_seconds,
        skipped,
    )


def summarize_week(events, week_start: dt.date, *, no_show_ids=frozenset()) -> WeekSchedule:
    first = monday_for(week_start)
    appointments, skipped = _week_appointments(events, first, no_show_ids=no_show_ids)
    days = tuple(_day_schedule(appointments, first + dt.timedelta(days=offset), skipped=skipped)
                 for offset in range(7))
    return WeekSchedule(
        first, days, len(appointments),
        sum(item.source == "bot" for item in appointments), sum(item.source == "alter" for item in appointments),
        sum(day.busy_seconds for day in days), sum(day.gap_seconds for day in days), skipped,
    )


async def _load_events(first, last, *, db=None, now=None):
    """One bounded scan. Only ownership metadata needed for mark identity is read."""
    try:
        events = await asyncio.wait_for(
            list_events({
                "timeMin": midnight(first).isoformat(),
                "timeMax": midnight(last).isoformat(),
                "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
                "fields": "nextPageToken,items(id,summary,status,start,end" +
                          (",extendedProperties)" if db is not None else ")"),
            }, operation="получение недельного расписания терапевта", max_pages=CALENDAR_MAX_PAGES),
            timeout=CALENDAR_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise CalendarServiceError("Не удалось полностью загрузить расписание. Попробуйте позже.") from None
    from .attendance import marked_occurrences
    marks = marked_occurrences(db, events, now=now or dt.datetime.now(DEFAULT_TIMEZONE)) if db is not None else frozenset()
    return events, marks


async def load_week(week_start: dt.date, *, db=None, now=None) -> WeekSchedule:
    first = monday_for(week_start)
    events, marks = await _load_events(first, first + dt.timedelta(days=7), db=db, now=now)
    return summarize_week(events, first, no_show_ids=marks)


async def load_day(day: dt.date, *, db=None, now=None) -> DaySchedule:
    first = monday_for(day)  # Validate before calendar I/O.
    events, marks = await _load_events(day, day + dt.timedelta(days=1), db=db, now=now)
    appointments, skipped = _week_appointments(events, first, no_show_ids=marks)
    return _day_schedule(appointments, day, skipped=skipped)
