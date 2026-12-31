"""Synthetic SQLite/Calendar/Telegram checks; never use production data or API."""
import asyncio
import datetime as dt
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy import select

from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import NotificationOutbox, TherapistDigestPreference
from appointment_bot.notifications import NotificationService
from appointment_bot.therapist_digests import (
    KINDS, Preference, TherapistDigestService, next_due, recent_due, report_period,
)

ADMIN = 1001


def when(text):
    return DEFAULT_TIMEZONE.localize(dt.datetime.fromisoformat(text))


@pytest.fixture
def digests(tmp_path, monkeypatch, migrated_scenario_template):
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN])
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "synthetic.sqlite3")
    clock = [when("2026-09-10T08:00").timestamp()]
    outbox = NotificationService(db, clock=lambda: clock[0])
    renderer = AsyncMock(return_value=["Synthetic schedule", "Synthetic second part"])
    service = TherapistDigestService(db, outbox, clock=lambda: clock[0], renderer=renderer)
    try:
        yield SimpleNamespace(db=db, clock=clock, outbox=outbox, renderer=renderer, service=service)
    finally:
        db.engine.dispose()


def save(app, kind="day", **changes):
    pref = app.service.get_preference(ADMIN, kind)
    values = {name: getattr(pref, name) for name in ("enabled", "minute", "weekday", "month_day")}
    values.update(changes)
    return app.service.update_preference(ADMIN, kind, **values, expected_version=pref.version)


def rows(app):
    with app.db.get_session() as session:
        return [dict(key=row.key, recipient_id=row.recipient_id, subject_id=row.subject_id,
                     status=row.status, text=row.text) for row in session.scalars(select(NotificationOutbox))]


def pref(kind="day", minute=540, weekday=6, month_day=0):
    return Preference(kind, True, minute, weekday, month_day, "a" * 32)


@pytest.mark.parametrize("preference,now,due,start,end", [
    (pref(), "2026-09-10T09:00", "2026-09-10T09:00", "2026-09-10", "2026-09-11"),
    (pref(), "2026-09-10T08:59", "2026-09-09T09:00", "2026-09-09", "2026-09-10"),
    (pref("week_plan", 1080), "2026-09-13T18:00", "2026-09-13T18:00", "2026-09-14", "2026-09-21"),
    (pref("week_plan", weekday=0), "2026-09-14T09:00", "2026-09-14T09:00", "2026-09-14", "2026-09-21"),
    (pref("week_result", 1260), "2026-09-13T21:00", "2026-09-13T21:00", "2026-09-07", "2026-09-14"),
    (pref("week_result", weekday=0), "2026-09-14T09:00", "2026-09-14T09:00", "2026-09-07", "2026-09-14"),
    (pref("week_result", 1260, 4), "2026-09-11T21:00", "2026-09-11T21:00", "2026-09-07", "2026-09-14"),
    (pref("month_result", 1260), "2028-02-29T21:00", "2028-02-29T21:00", "2028-02-01", "2028-03-01"),
    (pref("month_result", month_day=1), "2027-01-01T09:00", "2027-01-01T09:00", "2026-12-01", "2027-01-01"),
    (pref("month_result", 1260), "2026-10-01T00:30", "2026-09-30T21:00", "2026-09-01", "2026-10-01"),
])
def test_calendar_periods_are_explicit_moscow_windows(preference, now, due, start, end):
    actual = recent_due(preference, when(now).astimezone(dt.timezone.utc))
    assert actual == when(due)
    assert report_period(preference, actual) == (when(start), when(end))
    assert next_due(preference, when(now)) >= when(now)


@pytest.mark.parametrize("preference,now,expected", [
    (pref("month_result"), "2028-02-29T10:00", "2028-03-31T09:00"),
    (pref("month_result", month_day=1), "2026-12-01T10:00", "2027-01-01T09:00"),
    (pref("week_result", weekday=0), "2026-09-14T10:00", "2026-09-21T09:00"),
])
def test_next_send_handles_month_lengths_and_year_boundaries(preference, now, expected):
    assert next_due(preference, when(now)) == when(expected)


@pytest.mark.asyncio
async def test_defaults_off_no_api_and_settings_persist_without_client_profile(digests):
    app = digests
    assert [row.kind for row in app.service.list_preferences(ADMIN)] == list(KINDS)
    assert not any(row.enabled for row in app.service.list_preferences(ADMIN))
    assert await app.service.run_due() == 0
    app.renderer.assert_not_awaited()
    assert rows(app) == []
    saved = save(app, "week_result", enabled=True, minute=600, weekday=0)
    restarted = TherapistDigestService(app.db, app.outbox)
    assert restarted.get_preference(ADMIN, "week_result") == saved
    assert not restarted.get_preference(ADMIN, "day").enabled
    with app.db.get_session() as session:
        assert session.query(TherapistDigestPreference).count() == 1


@pytest.mark.parametrize("changes", [{"minute": -1}, {"minute": 1440}, {"minute": True},
                                      {"weekday": 7}, {"month_day": 2}, {"enabled": 1}])
def test_invalid_settings_rejected(digests, changes):
    with pytest.raises(ValueError):
        save(digests, **changes)


def test_authorization_stale_version_and_same_settings_are_safe(digests):
    app = digests
    with pytest.raises(ValueError):
        app.service.list_preferences(333)
    with pytest.raises(ValueError):
        app.service.get_preference(ADMIN, "forged")
    saved = save(app, enabled=True)
    assert save(app, enabled=True) == saved
    with pytest.raises(ValueError):
        app.service.update_preference(ADMIN, "day", enabled=False, minute=540,
                                      weekday=0, month_day=0, expected_version=None)


@pytest.mark.asyncio
async def test_one_period_enqueues_atomic_parts_once_even_after_restart(digests):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T09:00").timestamp()
    assert await app.service.run_due() == 1
    assert await app.service.run_due() == 0
    restarted = TherapistDigestService(app.db, app.outbox, clock=lambda: app.clock[0], renderer=app.renderer)
    assert await restarted.run_due() == 0
    assert len(rows(app)) == 2
    assert app.renderer.await_count == 1
    assert app.service.get_preference(ADMIN, "day").last_period == "2026-09-10"


@pytest.mark.asyncio
async def test_settings_after_due_do_not_send_past_report_but_next_day_works(digests):
    app = digests
    app.clock[0] = when("2026-09-10T09:05").timestamp()
    save(app, enabled=True)
    assert await app.service.run_due() == 0
    app.clock[0] = when("2026-09-11T09:00").timestamp()
    assert await app.service.run_due() == 1
    assert app.renderer.await_args.args[1].date() == dt.date(2026, 9, 11)


@pytest.mark.asyncio
async def test_bounded_catchup_not_a_backlog_and_no_yesterday_daily(digests):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T15:00").timestamp()
    assert await app.service.run_due() == 0
    app.clock[0] = when("2026-09-11T10:00").timestamp()
    assert await app.service.run_due() == 1
    assert "2026-09-11" in rows(app)[0]["key"]


@pytest.mark.asyncio
async def test_midnight_month_catchup_retains_previous_month(digests):
    app = digests
    save(app, "month_result", enabled=True)
    app.clock[0] = when("2026-10-01T01:00").timestamp()
    assert await app.service.run_due() == 1
    assert app.renderer.await_args.args[1:3] == (when("2026-09-01"), when("2026-10-01"))


@pytest.mark.asyncio
async def test_api_failure_has_no_false_empty_report_or_consumed_period(digests, caplog):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T09:00").timestamp()
    app.renderer.side_effect = RuntimeError("PRIVATE calendar URL and name")
    assert await app.service.run_due() == 0
    assert rows(app) == []
    assert app.service.get_preference(ADMIN, "day").last_period is None
    assert "PRIVATE" not in caplog.text
    app.renderer.side_effect = None
    assert await app.service.run_due() == 1


@pytest.mark.asyncio
async def test_partial_enqueue_failure_rolls_back_entire_report(digests, monkeypatch):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T09:00").timestamp()
    original, calls = app.outbox.enqueue, []
    def enqueue(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("Synthetic disk failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(app.outbox, "enqueue", enqueue)
    assert await app.service.run_due() == 0
    assert rows(app) == []
    assert app.service.get_preference(ADMIN, "day").last_period is None
    monkeypatch.setattr(app.outbox, "enqueue", original)
    assert await app.service.run_due() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disable", "reschedule", "remove_admin"])
async def test_calendar_await_cannot_resurrect_changed_preferences(digests, monkeypatch, change):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T09:00").timestamp()
    async def render(*args):
        if change == "remove_admin":
            monkeypatch.setattr(settings, "ADMIN_IDS", [])
        else:
            save(app, **({"enabled": False} if change == "disable" else {"minute": 600}))
        return ["Synthetic"]
    app.service.renderer = render
    assert await app.service.run_due() == 0
    assert rows(app) == []


@pytest.mark.asyncio
async def test_two_workers_share_durable_dedupe(digests):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T09:00").timestamp()
    entered, ready = [], asyncio.Event()
    async def render(*args):
        entered.append(True)
        if len(entered) == 2:
            ready.set()
        await ready.wait()
        return ["Synthetic"]
    first = TherapistDigestService(app.db, app.outbox, clock=lambda: app.clock[0], renderer=render)
    second = TherapistDigestService(app.db, app.outbox, clock=lambda: app.clock[0], renderer=render)
    assert sorted(await asyncio.gather(first.run_due(), second.run_due())) == [0, 1]
    assert len(rows(app)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disable", "time", "expired", "removed", "missing_validator", "none"])
async def test_private_outbox_checks_current_settings_before_delivery(digests, monkeypatch, change):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T09:00").timestamp()
    assert await app.service.run_due() == 1
    if change == "disable":
        save(app, enabled=False)
    elif change == "time":
        save(app, minute=600)
    elif change == "expired":
        app.clock[0] = when("2026-09-10T16:00").timestamp()
    elif change == "removed":
        monkeypatch.setattr(settings, "ADMIN_IDS", [])
    elif change == "missing_validator":
        app.outbox._validators.clear()
    bot = SimpleNamespace(send_message=AsyncMock())
    await app.outbox.deliver(bot)
    if change == "none":
        assert bot.send_message.await_count == 2
        for call in bot.send_message.await_args_list:
            assert call.kwargs["chat_id"] == ADMIN
            assert call.kwargs["protect_content"] is True
            assert call.kwargs["parse_mode"] is None
            assert call.kwargs["disable_web_page_preview"] is True
    else:
        bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_disable_reenable_does_not_duplicate_consumed_period_and_preview_is_readonly(digests):
    app = digests
    save(app, enabled=True)
    app.clock[0] = when("2026-09-10T09:00").timestamp()
    assert await app.service.run_due() == 1
    save(app, enabled=False)
    save(app, enabled=True, minute=600)
    app.clock[0] = when("2026-09-10T10:00").timestamp()
    assert await app.service.run_due() == 0
    before = rows(app)
    assert await app.service.preview(ADMIN, "day") == app.renderer.return_value
    assert rows(app) == before


@pytest.mark.asyncio
async def test_default_renderer_receives_database_but_custom_renderer_contract_stays_unchanged(digests, monkeypatch):
    from appointment_bot import therapist_digest_reports
    app = digests
    render = AsyncMock(return_value=["Synthetic report"])
    monkeypatch.setattr(therapist_digest_reports, "render_digest", render)
    app.service.renderer = None
    result = await app.service.preview(ADMIN, "week_result")
    assert result == ["Synthetic report"]
    assert render.await_args.kwargs == {"db": app.db}
    assert rows(app) == []
    app.service.renderer = app.renderer
    await app.service.preview(ADMIN, "week_result")
    assert app.renderer.await_args.kwargs == {}


@pytest.mark.asyncio
async def test_weekly_results_do_not_add_attendance_controls_to_outbox(digests):
    app = digests
    save(app, "week_result", enabled=True)
    app.clock[0] = when("2026-09-13T21:00").timestamp()
    assert await app.service.run_due() == 1
    assert await app.service.run_due() == 0
    with app.db.get_session() as session:
        reports = session.scalars(select(NotificationOutbox)).all()
        assert len(reports) == 2
        assert all(row.markup_json is None for row in reports)
        assert all("admin_attendance" not in row.text for row in reports)


@pytest.mark.asyncio
async def test_facade_uses_client_operation_guard(digests):
    from appointment_bot.scheduler import SchedulerService
    app = digests
    facade = SchedulerService(app.db, SimpleNamespace(), therapist_digests=app.service)
    async def run():
        assert facade._active_client_operations == 1
        return 7
    app.service.run_due = AsyncMock(side_effect=run)
    assert await facade.send_therapist_digests(SimpleNamespace()) == 7
    assert facade._active_client_operations == 0
