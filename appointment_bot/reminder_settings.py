"""Shared presentation of optional reminders; storage retains hour units."""

FIFTEEN_MINUTES_HOURS = 0.25  # Exact binary fraction; never round to integer hours.
DEFAULT_REMINDER_HOURS = FIFTEEN_MINUTES_HOURS
SESSION_HOUR_PRESETS = ((1, 2, 3), (6, 12, 24))


def reminder_intervals(primary, secondary=None) -> tuple[int | float, ...]:
    """Return unique enabled intervals without coercing strings or booleans."""
    return tuple(sorted({value for value in (primary, secondary)
                         if (type(value) is int and value > 0)
                         or (type(value) is float and value == FIFTEEN_MINUTES_HOURS)}, reverse=True))


def format_reminders(primary, secondary=None) -> str:
    intervals = reminder_intervals(primary, secondary)
    return " и ".join(format_reminder(hours) for hours in intervals) if intervals else "выключены"


def format_reminder(hours) -> str:
    """Describe one numbered reminder without renumbering independent settings."""
    if not reminder_intervals(hours):
        return "выключено"
    return "за 15 мин." if hours == FIFTEEN_MINUTES_HOURS else f"за {hours} ч."
