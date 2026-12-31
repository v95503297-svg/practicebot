"""Read-only calendar classification; these helpers never establish ownership."""

import datetime
import re

from .config import DEFAULT_TIMEZONE

_ALTER_TITLE = re.compile(r"^[^\w]*Alter:\s*\S", re.IGNORECASE)


def appointment_source(summary) -> str | None:
    """Recognize bot/Alter titles, including Alter's leading icons."""
    if not isinstance(summary, str):
        return None
    title = summary.strip()
    if title.startswith("Клиент записан"):
        return "bot"
    return "alter" if _ALTER_TITLE.match(title) else None


def event_interval(start, end):
    """Parse a timed event into the configured timezone; reject all-day/bad data."""
    if any(not isinstance(value, dict) or "date" in value for value in (start, end)):
        return None
    try:
        values = [datetime.datetime.fromisoformat(value["dateTime"]) for value in (start, end)]
        first, last = [
            DEFAULT_TIMEZONE.localize(value) if value.tzinfo is None else value.astimezone(DEFAULT_TIMEZONE)
            for value in values
        ]
        return (first, last) if last > first else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
