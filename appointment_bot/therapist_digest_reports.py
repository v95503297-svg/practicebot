"""Private, read-only therapist digests for exact half-open calendar periods.

Only a session whose start belongs to the requested period is counted. Calendar
records are not attendance records, and recognizing a title grants no ownership.
The caller is responsible for administrator authorization and protected delivery.
"""

from .config import SCHEDULE_LABEL
import datetime as dt
import re
from dataclasses import dataclass

from .calendar_event_types import appointment_source, event_interval
from .config import DEFAULT_TIMEZONE
from .google_calendar_gateway import list_events
from .statistics import excluded_statistics_chat_ids, format_duration, is_excluded_statistics_event
from .therapist_schedule import client_name, merge_intervals, midnight, monday_for

MAX_MESSAGE_UNITS = 3500
MAX_MESSAGES = 12
_DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_TITLES = {
    "day": "📅 Сессии на день",
    "week_plan": "📆 Предстоящая неделя",
    "week_result": "📊 Итоги недели",
    "month_result": "📊 Итоги месяца",
}
_CONTACT = re.compile(
    r"(?:[a-z][a-z\d+.-]*://|www\.)\S+|\b[^\s@]+@[^\s@]+\.[^\s@]+|"
    r"\b(?:[\w-]+\.)+[a-z]{2,63}(?:[/?#]\S*)?|(?<!\w)@[\w.]+|"
    r"(?<!\w)\+?\d[\d ()-]{5,}\d(?!\w)", re.IGNORECASE,
)
_FOOTER = (
    "Учтены записи через бота и Alter по дате начала. Личные события не показаны. "
    "Прошедшая запись без отметки пропуска считается проведённой, но не подтверждает посещение."
)


@dataclass(frozen=True)
class _Session:
    name: str
    source: str
    start: dt.datetime
    end: dt.datetime
    event_id: str = ""


def _name(summary: str, source: str) -> str:
    text = client_name(summary, source)
    if source == "alter":
        # Alter appends a login and consultation format in parentheses. They are
        # not needed in the digest, and a login should not become a contact link.
        text = text.partition("(")[0]
    elif text.startswith("Клиент записан"):
        # A damaged legacy title must not expose its unparsed remainder.
        return "Без имени"
    text = " ".join(_CONTACT.sub("", text).split()).strip(" ,;·—-")
    return (text if len(text) <= 100 else text[:99] + "…") or "Без имени"


def _sessions(events, lower, upper, *, excluded_ids=frozenset()):
    sessions, seen, skipped = [], set(), 0
    for event in events:
        if not isinstance(event, dict) or event.get("status") == "cancelled":
            continue
        source = appointment_source(event.get("summary"))
        if source is None:
            continue
        if is_excluded_statistics_event(event, excluded_ids):
            continue
        event_id = event.get("id")
        valid_id = isinstance(event_id, str) and bool(event_id)
        if valid_id:
            if event_id in seen:
                continue
            seen.add(event_id)
        interval = event_interval(event.get("start"), event.get("end"))
        if interval is not None and not lower <= interval[0] < upper:
            continue
        if not valid_id or interval is None:
            skipped += 1
            continue
        first, last = interval
        sessions.append(_Session(_name(event["summary"], source), source, first, last, event_id))
    sessions.sort(key=lambda item: (item.start, item.end, item.name, item.source))
    return sessions, skipped


def _units(text: str) -> int:
    # Telegram measures text in UTF-16 code units, not Python code points.
    return len(text.encode("utf-16-le")) // 2


def _date_range(lower, upper):
    last = (upper - dt.timedelta(microseconds=1)).date()
    if lower.date() == last:
        return f"{_DAYS[lower.weekday()]} {lower:%d.%m.%Y}"
    return f"{lower:%d.%m.%Y} — {last:%d.%m.%Y}"


def _messages(title, lower, upper, lines):
    """Bound delivery without silently losing appointments on huge calendars."""
    heading = f"{title}\n{_date_range(lower, upper)}\nВремя · {SCHEDULE_LABEL}."
    # Leave room for the same footer on whichever part becomes last, plus an
    # explicit truncation count and part labels. Individual lines are bounded.
    capacity = MAX_MESSAGE_UNITS - _units(heading + _FOOTER) - 220
    chunks, current, used, omitted, omitted_lines = [], [], 0, 0, 0
    for index, (line, _) in enumerate(lines):
        size = _units(line) + 1
        if current and used + size > capacity:
            chunks.append("\n".join(current))
            current, used = [], 0
            if len(chunks) == MAX_MESSAGES:
                omitted = sum(count for _, count in lines[index:])
                omitted_lines = len(lines) - index
                break
        current.append(line)
        used += size
    if current:
        chunks.append("\n".join(current))
    if not chunks:
        chunks.append("")
    messages = [
        heading + (f"\nЧасть {index + 1} из {len(chunks)}" if len(chunks) > 1 else "") + "\n\n" + chunk
        for index, chunk in enumerate(chunks)
    ]
    if omitted:
        messages[-1] += (
            f"\n\n… Не показано встреч: {omitted}. "
            "Полный список — в «Расписание» → «Неделя»."
        )
    elif omitted_lines:
        messages[-1] += "\n\n… Детали обзора сокращены: слишком большой период."
    messages[-1] += "\n\n" + _FOOTER
    return messages


def _session_line(item, now):
    ending = item.end.strftime("%H:%M")
    if item.end.date() != item.start.date():
        ending += item.end.strftime(" (%d.%m)")
    state = " · время прошло" if item.end <= now else " · сейчас" if item.start <= now else ""
    source = " [Alter]" if item.source == "alter" else ""
    return f"{item.start:%H:%M}–{ending} · {item.name}{source}{state}"


def _days(lower, upper):
    day = lower.date()
    while midnight(day) < upper:
        yield day
        day += dt.timedelta(days=1)


def _busy_seconds(sessions, lower, upper):
    # Clip cross-boundary sessions and merge overlapping appointments. This is
    # calendar workload for the included records, not hours actually worked.
    intervals = [(max(item.start, lower), min(item.end, upper)) for item in sessions]
    return sum((last - first).total_seconds() for first, last in merge_intervals(intervals))


def _render(kind, lower, upper, now, sessions, skipped, no_show_ids=frozenset(), *, excludes_tests=False):
    lines = [(f"Встреч: {len(sessions)} · Бот: {sum(item.source == 'bot' for item in sessions)}"
              f" · Alter: {sum(item.source == 'alter' for item in sessions)}", 0)]
    if excludes_tests:
        lines.append(("Тестовые аккаунты в итогах не учитываются.", 0))
    if skipped:
        lines.append((f"⚠️ Не удалось учесть записей с неполными данными: {skipped}. "
                      "Обзор может быть неполным.", 0))
    if kind.endswith("result"):
        elapsed = sum(item.end <= now for item in sessions)
        no_shows = sum(item.end <= now and item.event_id in no_show_ids for item in sessions)
        ongoing = sum(item.start <= now < item.end for item in sessions)
        upcoming = len(sessions) - elapsed - ongoing
        lines.extend([
            (f"Предположительно проведено: {elapsed - no_shows} · Отмечено пропусков: {no_shows}", 0),
            (f"Идут сейчас: {ongoing} · Ещё впереди: {upcoming}", 0),
            ("Занятость учтённых записей в периоде (без двойного счёта пересечений): "
             + format_duration(_busy_seconds(sessions, lower, upper)), 0),
        ])
        if now < upper:
            lines.append(("Итоги предварительные: период ещё не завершён.", 0))

    by_day = {}
    for item in sessions:
        by_day.setdefault(item.start.date(), []).append(item)
    if kind == "month_result":
        # A month can begin/end in a partial calendar week. Never include days
        # or session counts from a neighbouring month just to fill that week.
        first = lower.date()
        last = (upper - dt.timedelta(microseconds=1)).date()
        while first <= last:
            ending = min(last, monday_for(first) + dt.timedelta(days=6))
            count = sum(len(by_day.get(first + dt.timedelta(days=offset), ()))
                        for offset in range((ending - first).days + 1))
            lines.append((f"{first:%d.%m}–{ending:%d.%m} · Встреч: {count}", 0))
            first = ending + dt.timedelta(days=1)
    else:
        for day in _days(lower, upper):
            daily = by_day.get(day, ())
            lines.append((f"\n{_DAYS[day.weekday()]} {day:%d.%m} · Встреч: {len(daily)}", 0))
            if kind == "week_result":
                continue
            if not daily:
                lines.append(("Нет распознанных встреч; см. предупреждение о неполных данных."
                              if skipped else "Нет клиентских встреч", 0))
            lines.extend((_session_line(item, now), 1) for item in daily)
    return _messages(_TITLES[kind], lower, upper, lines)


async def render_digest(kind: str, start: dt.datetime, end: dt.datetime, now: dt.datetime, *, db=None) -> list[str]:
    """Read all pages once and render [start, end), without sending or writing.

    Calendar errors deliberately propagate: a failed read is never an empty day.
    ``now`` affects progress labels only, never the requested period boundaries.
    """
    if kind not in _TITLES:
        raise ValueError("Неизвестный вид обзора терапевта.")
    if any(not isinstance(value, dt.datetime) or value.tzinfo is None or value.utcoffset() is None
           for value in (start, end, now)):
        raise ValueError("Для обзора требуется время с часовым поясом.")
    if end <= start:
        raise ValueError("Конец периода должен быть позже начала.")
    lower, upper, current = (value.astimezone(DEFAULT_TIMEZONE) for value in (start, end, now))
    excluded_ids = excluded_statistics_chat_ids() if kind.endswith("result") else frozenset()
    events = await list_events({
        "timeMin": lower.isoformat(), "timeMax": upper.isoformat(),
        "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
        "fields": "nextPageToken,items(id,summary,status,start,end" +
                  (",extendedProperties)" if (db is not None and kind.endswith("result")) or excluded_ids else ")"),
    }, operation="получение обзора сессий терапевта")
    sessions, skipped = _sessions(events, lower, upper, excluded_ids=excluded_ids)
    no_show_ids = frozenset()
    if db is not None and kind.endswith("result"):
        from .attendance import marked_occurrences
        no_show_ids = marked_occurrences(db, events, now=current)
    return _render(kind, lower, upper, current, sessions, skipped, no_show_ids,
                   excludes_tests=bool(excluded_ids))
