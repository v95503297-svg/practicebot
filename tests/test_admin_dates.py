"""Administrative dates use the real current year, including February 29."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock
import warnings

import pytest

from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.handlers import admin_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("instant, args, expected", [
    ("2028-01-01T00:00:00+00:00", ["29-02"], dt.date(2028, 2, 29)),
    ("2027-12-31T22:30:00+00:00", ["29-02"], dt.date(2028, 2, 29)),
    ("2026-09-10T10:00:00+00:00", ["29-02"], None),
    ("2026-09-10T10:00:00+00:00", ["29-02-2028"], dt.date(2028, 2, 29)),
    ("2028-01-01T00:00:00+00:00", ["29-02-2027"], None),
    ("2028-01-01T00:00:00+00:00", ["31-04"], None),
    ("2026-09-10T10:00:00+00:00", ["25-09"], dt.date(2026, 9, 25)),
    ("2027-12-31T22:30:00+00:00", [], dt.date(2028, 1, 1)),
])
async def test_view_day_parses_short_dates_in_the_current_local_year(monkeypatch, instant, args, expected):
    fixed = dt.datetime.fromisoformat(instant)

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == DEFAULT_TIMEZONE
            return fixed.astimezone(tz)

    monkeypatch.setattr(admin_handlers, "datetime", Clock)
    send = AsyncMock()
    monkeypatch.setattr(admin_handlers, "send_day_appointments", send)
    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()),
                             effective_user=SimpleNamespace(id=settings.ADMIN_IDS[0]))
    context = SimpleNamespace(args=args)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        await admin_handlers.view_day(update, context)
    if expected is None:
        send.assert_not_awaited()
        update.message.reply_text.assert_awaited_once()
    else:
        send.assert_awaited_once_with(update, context, expected)
        update.message.reply_text.assert_not_awaited()
