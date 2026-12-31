"""Offline parser contracts: no bot configuration, database or external APIs."""

import pytest

from appointment_bot.waitlist_time import parse_time_window


@pytest.mark.parametrize("text,expected", [
    ("9:00 - 18:00", (540, 1080)),
    ("09:00–18:00", (540, 1080)),
    ("9–18", (540, 1080)),
    ("9—18", (540, 1080)),
    ("с 9 до 18", (540, 1080)),
    ("с 9:30 до 18:00", (570, 1080)),
    (" С 09:30 ДО 18 ", (570, 1080)),
    ("\t9:30\u00a0-\u00a018:45  ", (570, 1125)),
    ("с\u00a09\u00a0до\u00a018:45", (540, 1125)),
    ("0-24", (0, 1440)),
    ("00:00 - 24:00", (0, 1440)),
    ("23:59-24:00", (1439, 1440)),
    ("9-9:01", (540, 541)),
])
def test_parse_time_window_accepts_unambiguous_same_day_ranges(text, expected):
    assert parse_time_window(text) == expected


@pytest.mark.parametrize("text", [
    None, 918, ["9", "18"], b"9-18", "", "   ",
    "18-9", "9-9", "23:00-01:00", "24-24", "24-25",
    "9-24:01", "9-25", "9:60-18", "9-18:60",
    "9:0-18:00", "9:00-18:0", "009-18", "9-018", "-1-18",
    "９-18", "٩-18", "9:٣٠-18", "9.30-18.00",
    "с 9 до 18 завтра", "9-18 и 19-20", "9-18\n19-20",
    "9/18", "9 до 18", "с 9 - 18", "с 9", "до 18",
])
def test_parse_time_window_rejects_invalid_or_ambiguous_input(text):
    assert parse_time_window(text) is None
