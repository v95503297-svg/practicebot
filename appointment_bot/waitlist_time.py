"""Pure parsing of a single same-day time window, in minutes after midnight."""

import re


_TIME = r"([0-9]{1,2})(?::([0-9]{2}))?"
_WINDOWS = (
    re.compile(rf"\s*{_TIME}\s*[-–—]\s*{_TIME}\s*"),
    re.compile(rf"\s*с\s+{_TIME}\s+до\s+{_TIME}\s*", re.IGNORECASE),
)


def parse_time_window(text: str) -> tuple[int, int] | None:
    """Accept explicit hours/ranges; never infer an overnight or reversed range."""
    if not isinstance(text, str):
        return None
    match = next((result for pattern in _WINDOWS if (result := pattern.fullmatch(text))), None)
    if match is None:
        return None
    start_hour, start_minute, end_hour, end_minute = (
        int(value or "0") for value in match.groups()
    )
    if start_hour > 23 or start_minute > 59 or end_minute > 59:
        return None
    start = start_hour * 60 + start_minute
    end = end_hour * 60 + end_minute
    return (start, end) if start < end <= 24 * 60 else None
