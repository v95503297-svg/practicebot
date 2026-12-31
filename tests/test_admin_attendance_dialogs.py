"""Real local marks behind issued private cards; no Calendar writes or polling."""

from copy import deepcopy
from contextlib import asynccontextmanager
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import _clone_scenario_database
from telegram.error import BadRequest
from telegram.ext import Application

from appointment_bot import attendance, therapist_schedule as schedule
from appointment_bot.access_control import build_access_handler
from appointment_bot.config import settings
from appointment_bot.database_models import SessionAttendance
from appointment_bot.handlers import admin_attendance_handlers as cards, admin_week_handlers as weeks
from appointment_bot.handlers import admin_panel_handlers as panel, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler
from test_admin_week_handlers import update
from test_admin_week_schedule import MONDAY, event
from test_menu_scenarios import CLIENT_ID, MenuApplication, OfflineTelegramRequest


@asynccontextmanager
async def menu_application(db, service):
    # Attendance routes need no provider wiring. Rewiring unrelated booking
    # modules here would replace their exported facade identities for later tests.
    request, errors = OfflineTelegramRequest(), []
    app = (Application.builder().token("123:offline-test-token").request(request)
           .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
           .concurrent_updates(False).build())
    app.bot_data.update(db=db, attendance_service=service)
    conversation = build_conversation_handler()
    app.add_handler(build_access_handler(db), group=-100)
    app.add_handler(conversation)
    async def error_handler(_update, context):
        errors.append(type(context.error).__name__)
    app.add_error_handler(error_handler)
    async with app:
        yield MenuApplication(app, conversation, request, errors)
    assert not errors and not request.unexpected


@pytest.fixture
def case(tmp_path, monkeypatch, migrated_scenario_template):
    monkeypatch.setattr(settings, "ADMIN_IDS", [1001, 1002])
    monkeypatch.setattr(settings, "CALENDAR_ID", "synthetic-attendance-calendar")
    now = schedule.midnight(MONDAY) + dt.timedelta(hours=12)
    monkeypatch.setattr(weeks, "_now", lambda: now)
    events = [event("one", 9), event("alter", 10, source="alter"), event("future", 15)]
    listing = AsyncMock(side_effect=lambda *_args, **_kwargs: deepcopy(events))
    reading = AsyncMock(side_effect=lambda identity: deepcopy(next((item for item in events if item["id"] == identity), None)))
    monkeypatch.setattr(schedule, "list_events", listing)
    monkeypatch.setattr(attendance.calendar, "get_event", reading)
    forbidden = AsyncMock(side_effect=AssertionError("Calendar mutations are forbidden"))
    for name in ("create_event", "update_event", "delete_event"):
        monkeypatch.setattr(attendance.calendar, name, forbidden)
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "attendance-ui.sqlite3")
    service = attendance.AttendanceService(db, clock=lambda: now.timestamp())
    service.set_no_show = AsyncMock(wraps=service.set_no_show)
    context = SimpleNamespace(user_data={}, bot_data={"db": db, "attendance_service": service})
    yield SimpleNamespace(context=context, service=service, db=db, now=now, events=events,
                          listing=listing, reading=reading, forbidden=forbidden)
    forbidden.assert_not_awaited()
    db.engine.dispose()


def payload(case, action, *, card=True):
    data = case.context.user_data[c.UD_ADMIN_ATTENDANCE if card else c.UD_ADMIN_WEEK]
    prefix = "admin_attendance" if card else "admin_week"
    return f"{prefix}:{action}:{data['token']}"


async def open_card(case, index=0):
    await weeks.show_day(update(), case.context, MONDAY)
    await weeks.week_callback(update(data=payload(case, f"event_{index}", card=False)), case.context)


def mark_rows(case):
    with case.db.get_session() as session:
        return [(row.event_id, row.no_show, row.version) for row in session.query(SessionAttendance).all()]


@pytest.mark.asyncio
@pytest.mark.parametrize("index,identity", [(0, "one"), (1, "alter")])
async def test_day_card_mark_undo_and_return_reloads_local_marker(case, index, identity):
    await open_card(case, index)
    initial = case.context.user_data[c.UD_ADMIN_ATTENDANCE]["snapshot"]
    assert initial.event_id == identity and not initial.no_show
    mark = payload(case, "mark")
    clicked = update(data=mark)
    await cards.attendance_callback(clicked, case.context)
    assert "Пропуск отмечен" in clicked.callback_query.edit_message_text.await_args.args[0]
    assert mark_rows(case)[0][:2] == (identity, 1)
    assert case.service.set_no_show.await_count == 1
    await cards.attendance_callback(update(data=mark), case.context)
    assert case.service.set_no_show.await_count == 1
    await cards.attendance_callback(update(data=payload(case, "back")), case.context)
    assert c.UD_ADMIN_ATTENDANCE not in case.context.user_data
    assert c.UD_ADMIN_WEEK in case.context.user_data
    await weeks.week_callback(update(data=payload(case, f"event_{index}", card=False)), case.context)
    assert case.context.user_data[c.UD_ADMIN_ATTENDANCE]["snapshot"].no_show
    await cards.attendance_callback(update(data=payload(case, "undo")), case.context)
    assert mark_rows(case)[0][1] == 0
    assert case.service.set_no_show.await_count == 2


@pytest.mark.asyncio
async def test_retry_after_post_commit_read_failure_only_reads_saved_mark(case, monkeypatch):
    await open_card(case)
    read_event = case.service.get_event
    monkeypatch.setattr(case.service, "get_event", AsyncMock(side_effect=attendance.AttendanceError("offline")))
    mark = payload(case, "mark")
    await cards.attendance_callback(update(data=mark), case.context)
    saved = mark_rows(case)
    assert saved[0][:2] == ("one", 1)
    assert case.service.set_no_show.await_count == 1
    monkeypatch.setattr(case.service, "get_event", read_event)
    retry = payload(case, "view")
    await cards.attendance_callback(update(data=retry), case.context)
    assert case.context.user_data[c.UD_ADMIN_ATTENDANCE]["snapshot"].no_show
    assert "undo" in case.context.user_data[c.UD_ADMIN_ATTENDANCE]["actions"]
    await cards.attendance_callback(update(data=retry), case.context)
    await cards.attendance_callback(update(data=mark), case.context)
    assert case.service.set_no_show.await_count == 1
    assert mark_rows(case) == saved


@pytest.mark.asyncio
async def test_future_card_has_no_mark_and_rejects_manufactured_action(case):
    await cards.begin_for_event(update(), case.context, "future", return_day=MONDAY)
    data = case.context.user_data[c.UD_ADMIN_ATTENDANCE]
    assert data["actions"] == {"back"}
    await cards.attendance_callback(update(data=payload(case, "mark")), case.context)
    case.service.set_no_show.assert_not_awaited()
    assert mark_rows(case) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["expired", "wrong-message", "forged", "other-admin", "client", "group", "new-menu", "restart"])
async def test_invalid_or_old_card_never_mutates(case, invalid):
    await open_card(case)
    value = payload(case, "mark")
    args = {}
    if invalid == "expired":
        case.context.user_data[c.UD_ADMIN_ATTENDANCE]["expires"] = 0
    elif invalid == "wrong-message":
        args["message_id"] = 51
    elif invalid == "forged":
        value = "admin_attendance:mark:0000000000000000"
    elif invalid in ("other-admin", "client"):
        args["user_id"] = 1002 if invalid == "other-admin" else 2002
    elif invalid == "group":
        args["private"] = False
    elif invalid == "new-menu":
        await panel.open_menu(update(), case.context)
    else:
        case.context.user_data.clear()
    case.reading.reset_mock()
    await cards.attendance_callback(update(data=value, **args), case.context)
    case.service.set_no_show.assert_not_awaited()
    case.reading.assert_not_awaited()
    assert mark_rows(case) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["move", "rename", "delete", "cancel", "owner", "calendar"])
async def test_external_calendar_change_after_card_cannot_mark_wrong_session(case, change, monkeypatch):
    await open_card(case)
    value = payload(case, "mark")
    if change == "move":
        case.events[0]["start"]["dateTime"] = (case.now + dt.timedelta(hours=2)).isoformat()
        case.events[0]["end"]["dateTime"] = (case.now + dt.timedelta(hours=3)).isoformat()
    elif change == "rename":
        case.events[0]["summary"] = "Клиент записан (Someone else)"
    elif change == "delete":
        case.events.pop(0)
    elif change == "cancel":
        case.events[0]["status"] = "cancelled"
    elif change == "calendar":
        monkeypatch.setattr(settings, "CALENDAR_ID", "another-calendar")
    else:
        case.events[0]["extendedProperties"] = {"private": {"telegram_chat_id": "9999"}}
    await cards.attendance_callback(update(data=value), case.context)
    assert mark_rows(case) == []
    assert not case.context.user_data[c.UD_ADMIN_ATTENDANCE]["actions"] & {"mark", "undo"}


@pytest.mark.asyncio
async def test_role_revoked_during_fresh_read_cannot_mark(case, monkeypatch):
    await open_card(case)
    async def revoked(identity):
        monkeypatch.setattr(settings, "ADMIN_IDS", [])
        return deepcopy(case.events[0])
    case.reading.side_effect = revoked
    await cards.attendance_callback(update(data=payload(case, "mark")), case.context)
    assert mark_rows(case) == []


@pytest.mark.asyncio
async def test_telegram_failure_after_commit_invalidates_button_but_keeps_mark(case):
    await open_card(case)
    value = payload(case, "mark")
    clicked = update(data=value)
    clicked.callback_query.edit_message_text.side_effect = BadRequest("synthetic private error")
    await cards.attendance_callback(clicked, case.context)
    assert mark_rows(case)[0][1] == 1
    assert "token" not in case.context.user_data[c.UD_ADMIN_ATTENDANCE]
    await cards.attendance_callback(update(data=value), case.context)
    assert case.service.set_no_show.await_count == 1
    await open_card(case)
    assert case.context.user_data[c.UD_ADMIN_ATTENDANCE]["snapshot"].no_show


@pytest.mark.asyncio
async def test_no_state_resurrection_after_leaving_during_read(case):
    async def leaving(_identity):
        await panel.open_menu(update(), case.context)
        return deepcopy(case.events[0])
    case.reading.side_effect = leaving
    opened = update()
    assert await cards.begin_for_event(opened, case.context, "one", return_day=MONDAY) is None
    assert c.UD_ADMIN_ATTENDANCE not in case.context.user_data
    opened.effective_message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_return_from_week_card_keeps_day_page_and_week_parent(case):
    await weeks.show_week(update(), case.context, week_start=MONDAY)
    await weeks.week_callback(update(data=payload(case, "day_0", card=False)), case.context)
    await weeks.week_callback(update(data=payload(case, "event_0", card=False)), case.context)
    await cards.attendance_callback(update(data=payload(case, "back")), case.context)
    data = case.context.user_data[c.UD_ADMIN_WEEK]
    assert data["day"] == 0 and not data["direct"] and data["page"] == 0
    assert "overview" in data["actions"] and "back" not in data["actions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["today", "date", "command", "week"])
async def test_real_ptb_schedule_to_card_mark_undo_back(case, monkeypatch, entry):
    monkeypatch.setattr(settings, "ADMIN_IDS", [CLIENT_ID])
    monkeypatch.setattr(settings, "CALENDAR_ID", "synthetic-calendar")
    day = dt.datetime.now(schedule.DEFAULT_TIMEZONE).date()
    start = schedule.midnight(day)
    now = start + dt.timedelta(hours=4)
    raw = event("synthetic-instance", start={"dateTime": start.isoformat()},
                end={"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
                extendedProperties={"private": {"telegram_chat_id": str(CLIENT_ID)}})
    monkeypatch.setattr(weeks, "_now", lambda: now)
    monkeypatch.setattr(schedule, "list_events", AsyncMock(return_value=[raw]))
    monkeypatch.setattr(attendance.calendar, "get_event", AsyncMock(return_value=raw))
    service = attendance.AttendanceService(case.db, clock=lambda: now.timestamp())
    async with menu_application(case.db, service) as app:
        if entry == "today":
            await app.send(panel.TODAY)
        elif entry == "date":
            await app.send(panel.DATE)
            await app.send(day.strftime("%d.%m.%Y"))
        elif entry == "command":
            await app.send("/view_day")
        else:
            await app.send(panel.WEEK)
            await app.click(f"admin_week:day_{day.weekday()}:")
        assert app.state == State.ADMIN_PANEL
        await app.click("admin_week:event_0:")
        stale, old_message = await app.click("admin_attendance:mark:")
        assert (await service.get_event(CLIENT_ID, raw["id"])).no_show
        await app.click("admin_attendance:undo:")
        assert not (await service.get_event(CLIENT_ID, raw["id"])).no_show
        await app.click("admin_attendance:back:")
        assert c.UD_ADMIN_WEEK in app.app.user_data[CLIENT_ID]
        await app.send(data=stale, message_id=old_message)
        assert not (await service.get_event(CLIENT_ID, raw["id"])).no_show
        assert app.state == State.ADMIN_PANEL
        await app.send(panel.BACK)
        assert c.UD_ADMIN_ATTENDANCE not in app.app.user_data[CLIENT_ID]
        assert c.UD_ADMIN_WEEK not in app.app.user_data[CLIENT_ID]
