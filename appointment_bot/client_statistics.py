"""Read-only client history; completed Calendar appointments are not proof of attendance."""

import asyncio
import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime

from pytz import timezone

from .attendance import AttendanceUnavailable, marked_occurrences
from .calendar_event_types import appointment_source
from .google_calendar_client import CalendarServiceError
from .google_calendar_gateway import list_events
from .repositories import DatabaseOperationError

HISTORY_TIMEOUT_SECONDS = 20
HISTORY_MAX_PAGES = 20
from .config import DEFAULT_TIMEZONE as MOSCOW
_UNAVAILABLE = "Не удалось полностью загрузить историю встреч. Попробуйте позже."
_DATE_FORMAT = "Введите дату в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД."


class HistoryUnavailable(CalendarServiceError):
    """A missing/partial snapshot must never become a successful zero count."""


class PeriodRejected(ValueError):
    """Safe, user-facing rejection of a date or interval."""


@dataclass(frozen=True)
class Occurrence:
    start: datetime
    end: datetime
    no_show: bool


@dataclass(frozen=True)
class History:
    chat_id: int
    as_of: datetime
    first_date: date | None
    items: tuple[Occurrence, ...]
    skipped: int = 0


@dataclass(frozen=True)
class Summary:
    past_count: int
    no_show_count: int
    first_start: datetime | None
    last_start: datetime | None


def _owner(event):
    properties = event.get("extendedProperties")
    private = properties.get("private") if isinstance(properties, dict) else None
    value = private.get("telegram_chat_id") if isinstance(private, dict) else None
    if type(value) is not int and not (
        isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value)
    ):
        return None
    owner = int(value)
    return owner if 0 < owner < 2**63 else None


def _interval(event):
    """Calendar timed values must carry an offset; ambiguous/all-day values are skipped."""
    try:
        values = []
        for name in ("start", "end"):
            part = event.get(name)
            if not isinstance(part, dict) or "date" in part:
                return None
            raw = part.get("dateTime")
            if not isinstance(raw, str) or "T" not in raw:
                return None
            value = datetime.fromisoformat(raw)
            if value.tzinfo is None or value.utcoffset() is None:
                return None
            values.append(value.astimezone(MOSCOW))
        start, end = values
        return (start, end) if start < end else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _completed(events, chat_id, now):
    candidates, observed, conflicts, malformed = {}, {}, set(), set()
    missing_ids = 0
    for event in events:
        if not isinstance(event, dict):
            raise HistoryUnavailable(_UNAVAILABLE)
        own = _owner(event) == chat_id and appointment_source(event.get("summary")) == "bot"
        event_id = event.get("id")
        if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", event_id):
            if own and event.get("status") != "cancelled":
                missing_ids += 1
            continue
        # Detect contradictory pages independently of order, including a duplicate
        # that became foreign/cancelled/malformed while pagination was in flight.
        signature = (event.get("summary"), event.get("status", "confirmed"),
                     event.get("extendedProperties"), event.get("start"), event.get("end"))
        if event_id in observed and observed[event_id] != signature:
            conflicts.add(event_id)
        observed[event_id] = signature
        if not own or event.get("status") == "cancelled":
            continue
        interval = _interval(event)
        if interval is None or event.get("status", "confirmed") not in ("confirmed", "tentative"):
            malformed.add(event_id)
            continue
        if interval[1] <= now:
            candidates[event_id] = (event, interval)
    uncertain = malformed | (conflicts & candidates.keys())
    for event_id in conflicts | malformed:
        candidates.pop(event_id, None)
    return candidates, len(uncertain) + missing_ids


async def load_history(db, chat_id: int, now: datetime) -> History:
    """Load all surviving completed own sessions once, bounded by time and pages.

    No lower date bound: neither profile creation nor a fixed lookback describes
    the first surviving appointment. Titles are needed only for classification
    and the existing no-show fingerprint; no raw Calendar data enters History.
    """
    if type(chat_id) is not int or not 0 < chat_id < 2**63:
        raise HistoryUnavailable(_UNAVAILABLE)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise HistoryUnavailable("Не удалось проверить текущее время. Откройте статистику заново.")
    now = now.astimezone(MOSCOW)
    params = {
        "timeMax": now.isoformat(),
        "singleEvents": True,
        "showDeleted": False,
        "orderBy": "startTime",
        "privateExtendedProperty": f"telegram_chat_id={chat_id}",
        "fields": "nextPageToken,items(id,summary,status,start,end,extendedProperties(private(telegram_chat_id)))",
    }
    try:
        events = await asyncio.wait_for(
            list_events(params, operation="получение истории встреч", max_pages=HISTORY_MAX_PAGES,
                        require_full_access=True),
            timeout=HISTORY_TIMEOUT_SECONDS,
        )
        if not isinstance(events, list):
            raise HistoryUnavailable(_UNAVAILABLE)
        candidates, skipped = _completed(events, chat_id, now)
        no_shows = marked_occurrences(db, [event for event, _ in candidates.values()], now=now)
    except (CalendarServiceError, DatabaseOperationError, AttendanceUnavailable, TimeoutError):
        raise HistoryUnavailable(_UNAVAILABLE) from None
    if not candidates and skipped:
        raise HistoryUnavailable(_UNAVAILABLE)
    items = tuple(sorted((Occurrence(start, end, event_id in no_shows)
                          for event_id, (_, (start, end)) in candidates.items()),
                         key=lambda item: (item.start, item.end)))
    return History(chat_id, now, items[0].start.date() if items else None, items, skipped)


def parse_date(raw: str) -> date:
    if not isinstance(raw, str):
        raise PeriodRejected(_DATE_FORMAT)
    raw = raw.strip()
    try:
        if re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", raw):
            day, month, year = map(int, raw.split("."))
            return date(year, month, day)
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
            return date.fromisoformat(raw)
    except ValueError:
        pass
    raise PeriodRejected(_DATE_FORMAT)


def preset_range(history: History, months: int | None) -> tuple[date, date] | None:
    if months is not None and (type(months) is not int or months not in {1, 3, 6, 12}):
        raise PeriodRejected("Выберите период кнопками статистики.")
    if history.first_date is None:
        return None
    end = history.as_of.astimezone(MOSCOW).date()
    if months is None:
        return history.first_date, end
    index = max(12, end.year * 12 + end.month - 1 - months)
    year, month = divmod(index, 12)
    month += 1
    start = date(year, month, min(end.day, calendar.monthrange(year, month)[1]))
    return max(history.first_date, start), end


def validate_period(history: History, start_date: date, end_date: date) -> None:
    """Validate input bounds without scanning or counting any meetings."""
    if type(start_date) is not date or type(end_date) is not date:
        raise PeriodRejected(_DATE_FORMAT)
    if start_date > end_date:
        raise PeriodRejected("Дата начала должна быть не позже даты окончания.")
    today = history.as_of.astimezone(MOSCOW).date()
    if start_date > today or end_date > today:
        raise PeriodRejected("Период не может включать будущие даты.")
    if history.first_date is None:
        raise PeriodRejected("В истории пока нет завершённых встреч.")
    if start_date < history.first_date:
        raise PeriodRejected("Дата начала не может быть раньше первой встречи: "
                             f"{history.first_date:%d.%m.%Y}.")


def summarize(history: History, start_date: date, end_date: date) -> Summary:
    validate_period(history, start_date, end_date)
    past_count = no_show_count = 0
    first_start = last_start = None
    for item in history.items:
        if (not start_date <= item.start.astimezone(MOSCOW).date() <= end_date
                or item.end > history.as_of):
            continue
        if item.no_show:
            no_show_count += 1
        else:
            past_count += 1
        if first_start is None or item.start < first_start:
            first_start = item.start
        if last_start is None or item.start > last_start:
            last_start = item.start
    return Summary(past_count, no_show_count, first_start, last_start)
