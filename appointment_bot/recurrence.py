"""Pure recurring schedule validation, identity, display and date calculation.

One rule contains either one weekly/fortnightly slot or two distinct weekly
weekdays. Dates are local calendar dates; timezone and Calendar IO belong to
callers. Missing extension fields retain the historical weekly behaviour.
"""

import datetime as dt
import heapq
import re


_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
_DAYS = (
    "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье",
)
_FIELDS = (
    "day_of_week", "time", "interval_weeks", "anchor_date", "second_day_of_week", "second_time",
)
FREQUENCIES = {"weekly": "Раз в неделю", "twice": "Два раза в неделю", "fortnightly": "Раз в две недели"}


def schedule_from_selection(frequency, date, time, *, second_date=None, second_time=None):
    if frequency not in FREQUENCIES:
        raise ValueError("Неизвестная периодичность.")
    first = dt.date.fromisoformat(date)
    rule = dict(day_of_week=first.weekday(), time=time, interval_weeks=2 if frequency == "fortnightly" else 1,
                anchor_date=date, second_day_of_week=None, second_time=None)
    if frequency == "twice":
        second = dt.date.fromisoformat(second_date)
        if not 1 <= (second - first).days <= 6:
            raise ValueError("Вторая встреча должна быть в ближайшие 6 дней после первой.")
        rule.update(second_day_of_week=second.weekday(), second_time=second_time)
    elif second_date is not None or second_time is not None:
        raise ValueError("Для этой периодичности выберите одно время.")
    schedule_signature(rule)
    return rule


def recurring_times(rule):
    """Permanent weekday/time claims in each half of a repeating two-week cycle."""
    day, time, weeks, anchor, second_day, second_time = _validated(rule)
    if weeks == 2:
        return {(day, time, (dt.date.fromisoformat(anchor).toordinal() // 7) % 2)}
    keys = {(day, time, 0), (day, time, 1)}
    if second_day is not None:
        keys.update(((second_day, second_time, 0), (second_day, second_time, 1)))
    return keys


def _value(rule, field, default=None):
    return rule.get(field, default) if isinstance(rule, dict) else getattr(rule, field, default)


def _validated(rule):
    day = _value(rule, "day_of_week")
    time = _value(rule, "time")
    interval = _value(rule, "interval_weeks", 1)
    anchor = _value(rule, "anchor_date")
    second_day = _value(rule, "second_day_of_week")
    second_time = _value(rule, "second_time")
    if type(day) is not int or not 0 <= day <= 6:
        raise ValueError("День недели должен быть числом от 0 до 6.")
    if not isinstance(time, str) or not _TIME.fullmatch(time):
        raise ValueError("Время должно быть в формате ЧЧ:ММ от 00:00 до 23:59.")
    if type(interval) is not int or interval not in (1, 2):
        raise ValueError("Интервал должен быть равен одной или двум неделям.")
    if anchor is not None:
        try:
            parsed = dt.date.fromisoformat(anchor)
        except (TypeError, ValueError) as exc:
            raise ValueError("Некорректная дата начала регулярной записи.") from exc
        if parsed.isoformat() != anchor or parsed.weekday() != day:
            raise ValueError("Дата начала должна совпадать с первым выбранным днём недели.")
    if interval == 2 and anchor is None:
        raise ValueError("Для записи раз в две недели нужна дата первой встречи.")
    if second_day is not None or second_time is not None:
        if (type(second_day) is not int or not 0 <= second_day <= 6
                or second_day == day or interval != 1):
            raise ValueError("Для двух встреч в неделю выберите два разных дня.")
        if not isinstance(second_time, str) or not _TIME.fullmatch(second_time):
            raise ValueError("Время второй встречи должно быть в формате ЧЧ:ММ.")
        if anchor is None:
            raise ValueError("Для двух встреч в неделю нужна дата первой встречи.")
    return day, time, interval, anchor, second_day, second_time


def schedule_signature(rule):
    """Validate a rule and return all fields affecting reservations.

    Historical weekly signatures stay two items long so already saved dialogs
    and recovery operations remain comparable after an upgrade.
    """
    schedule = _validated(rule)
    if schedule[2:] == (1, None, None, None):
        return schedule[:2]
    return schedule


def rule_snapshot(rule):
    """Detached identity including cadence; an absent rule has an empty tuple."""
    return () if rule is None else (_value(rule, "id"), *schedule_signature(rule))


def rule_from_snapshot(snapshot):
    """Read an old or extended detached identity without losing its cadence."""
    if not isinstance(snapshot, (tuple, list)) or len(snapshot) not in (3, 7):
        raise ValueError("Некорректный снимок регулярного расписания.")
    rule = {"id": snapshot[0], **dict(zip(_FIELDS, snapshot[1:]))}
    schedule_signature(rule)
    return rule


def _slot_dates(day, time, interval, anchor, start, end):
    first = max(start, anchor) if anchor else start
    offset = (day - first.weekday()) % 7
    if (end - first).days < offset:
        return
    first += dt.timedelta(days=offset)
    if interval == 2 and (first - anchor).days % 14:
        if (end - first).days < 7:
            return
        first += dt.timedelta(days=7)
    step = dt.timedelta(weeks=interval)
    while first <= end:
        yield first, time
        # Avoid date overflow even for callers querying through date.max.
        if end - first < step:
            break
        first += step


def iter_occurrences(rule, start_date, end_date):
    """Yield chronological (date, HH:MM) pairs in inclusive date bounds."""
    day, time, interval, anchor_text, second_day, second_time = _validated(rule)
    if type(start_date) is not dt.date or type(end_date) is not dt.date:
        raise ValueError("Границы расписания должны быть календарными датами.")
    if start_date > end_date:
        return
    anchor = dt.date.fromisoformat(anchor_text) if anchor_text else None
    slots = [_slot_dates(day, time, interval, anchor, start_date, end_date)]
    if second_day is not None:
        slots.append(_slot_dates(second_day, second_time, 1, anchor, start_date, end_date))
    yield from heapq.merge(*slots)


def matches_occurrence(rule, target_date, time):
    """Whether a specific local date/time belongs to this validated rule."""
    return any(slot_time == time for _, slot_time in iter_occurrences(rule, target_date, target_date))


def format_schedule(rule):
    """Human-readable Russian description including fortnightly phase."""
    day, time, interval, anchor, second_day, second_time = _validated(rule)
    first = f"{_DAYS[day]}, {time}"
    if second_day is not None:
        return f"Два раза в неделю: {first} и {_DAYS[second_day]}, {second_time}"
    if interval == 2:
        first_date = dt.date.fromisoformat(anchor).strftime("%d.%m.%Y")
        return f"Раз в две недели: {first} (с {first_date})"
    return f"Раз в неделю: {first}"
