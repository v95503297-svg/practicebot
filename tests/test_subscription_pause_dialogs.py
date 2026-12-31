"""Offline PTB routing + real pause/SQLite/Calendar gateway, not live API e2e."""

from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
import inspect
from itertools import count
from types import SimpleNamespace

import pytest
from scenario_support import seed_completed_meeting
from sqlalchemy.exc import SQLAlchemyError
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import bot_keyboards, google_calendar_services as calendar, recurring_pauses, scheduler_recurring, texts
from appointment_bot.access_control import UserAccessRepository, build_access_handler
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.containers import Container
from appointment_bot.database_models import Client, PendingReschedule
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.handlers import constants as c, reschedule_handlers, start_handlers, subscription_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler
from appointment_bot.repositories import RecurringBookingRepository
from appointment_bot.scheduler import SchedulerService
from test_menu_scenarios import BOT_USER, OfflineTelegramRequest


@pytest.fixture
def pause_ui(booking_scenario, monkeypatch):
    scenario = booking_scenario
    now = [dt.datetime.now(DEFAULT_TIMEZONE)]
    monkeypatch.setattr(recurring_pauses, "_now", lambda: now[0])
    pacing = count(step=2)
    monkeypatch.setattr(scheduler_recurring, "time", SimpleNamespace(monotonic=pacing.__next__))
    container = Container()
    container.db.override(scenario.db)
    container.booking_service.override(scenario.booking)
    originals = {name: value for name, value in vars(subscription_handlers).items() if inspect.isfunction(value)}
    container.wire(modules=[subscription_handlers])

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        scheduler = SchedulerService(scenario.db, scenario.booking)
        app.bot_data.update(db=scenario.db, di_container=container, scheduler_service=scheduler)
        conversation = build_conversation_handler()
        app.add_handler(build_access_handler(scenario.db), group=-100)
        app.add_handler(reschedule_handlers.build_pending_reschedule_guard(scenario.db), group=-90)
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))

        async def on_error(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(on_error)
        sequence = 0

        async def send(text=None, *, data=None, user_id=101, chat_id=None, chat_type="private"):
            nonlocal sequence
            sequence += 1
            user = {"id": user_id, "is_bot": False, "first_name": "Synthetic client"}
            message = {"message_id": 1000, "date": 1, "from": user,
                       "chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type}}
            payload = {"update_id": sequence}
            if data is None:
                message["text"] = text
                if text.startswith("/"):
                    message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
                payload["message"] = message
            else:
                message["from"] = BOT_USER
                payload["callback_query"] = {"id": f"pause-{sequence}", "chat_instance": "offline",
                                             "from": user, "data": data, "message": message}
            await app.process_update(Update.de_json(payload, app.bot))
            assert errors == []
            assert request.unexpected == []

        def button(prefix):
            for call in reversed(request.calls):
                for row in call["parameters"].get("reply_markup", {}).get("inline_keyboard", []):
                    for item in row:
                        if item.get("callback_data", "").startswith(prefix):
                            return item["callback_data"]
            raise AssertionError(f"Missing rendered callback: {prefix}")

        async with app:
            yield SimpleNamespace(app=app, send=send, button=button, request=request, scheduler=scheduler,
                                  state=lambda: conversation._conversations.get((101, 101)))
        assert errors == []

    try:
        yield SimpleNamespace(application=application, scenario=scenario, now=now)
    finally:
        container.unwire()
        for name, function in originals.items():
            setattr(subscription_handlers, name, function)


async def seed(ui):
    """The actual recurring scheduler creates automatic, not forged, metadata."""
    scenario = ui.scenario
    seed_completed_meeting(scenario)
    first = scenario.calendar.add_slot("manual-first", days=2)
    scenario.calendar.add_slot("automatic-second", days=9)
    scenario.calendar.add_slot("automatic-third", days=16)
    weekday = dt.datetime.fromisoformat(first["start"]["dateTime"]).weekday()
    result = await scenario.recurring.replace_subscription_and_book(
        chat_id=101, day_of_week=weekday, time="12:00", user_name="Synthetic client",
        telegram_contact=None, slot_info=scenario.calendar.slot(first), expected_rule=(),
    )
    await scenario.recurring.process_recurring_bookings(scenario.context)
    assert [event_id for event_id, _ in scenario.calendar.writes] == [
        "manual-first", "automatic-second", "automatic-third",
    ]
    return result.subscription_id


async def preview(ui, app):
    await app.send("/pause")
    await app.send((ui.scenario.calendar.today + dt.timedelta(days=20)).strftime("%d.%m.%Y"))
    return app.button("recurring_pause:confirm:")


def rendered(app):
    return "\n".join(call["parameters"].get("text", "") for call in app.request.calls)


@pytest.mark.asyncio
async def test_preview_releases_only_automatic_dates_once_and_status_survives_restart(pause_ui):
    ui = pause_ui
    rule_id = await seed(ui)
    manual = deepcopy(ui.scenario.calendar.events["manual-first"])
    async with ui.application() as app:
        # A cold reply-menu button takes the same registered entry point as /pause.
        await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        markup = app.request.calls[-1]["parameters"]["reply_markup"]
        assert texts.PAUSE_SUBSCRIPTION_TEXT in str(markup)
        await app.send(texts.PAUSE_SUBSCRIPTION_TEXT)
        confirmation = await preview(ui, app)
        assert len(ui.scenario.calendar.writes) == 3
        assert app.scheduler.pauses.status(101) is None
        draft = app.app.user_data[101][c.UD_PAUSE_DRAFT]["preview"]
        assert [target["id"] for target in draft["targets"]] == ["automatic-second", "automatic-third"]
        assert [target["id"] for target in draft["preserved"]] == ["manual-first"]
        text = rendered(app)
        for days in (2, 9, 16, 19, 20):
            assert (ui.scenario.calendar.today + dt.timedelta(days=days)).strftime("%d.%m.%Y") in text
        assert "включительно" in text and "Останутся обычные" in text
        assert "automatic-second" not in text and "@scenario" not in text
        await app.send(data=confirmation)
        saved = app.scheduler.pauses.status(101)
        assert (saved["phase"], saved["requested"], saved["cancelled"], saved["remaining"]) == ("active", 2, 2, 0)
        buttons = app.request.calls[-1]['parameters']['reply_markup']['inline_keyboard']
        assert not any(b.get('callback_data') == 'recurring_pause:status' for row in buttons for b in row)
        assert c.UD_PAUSE_DRAFT not in app.app.user_data[101]
        await app.send(data=confirmation)
        assert app.scheduler.pauses.status(101) == saved
    assert ui.scenario.calendar.events["manual-first"] == manual
    assert [event_id for event_id, _ in ui.scenario.calendar.writes[3:]] == ["automatic-second", "automatic-third"]
    with ui.scenario.db.get_session() as session:
        assert RecurringBookingRepository(session).get_by_chat_id(101).id == rule_id
    async with ui.application() as restarted:
        await restarted.send(data="recurring_pause:status")
        assert restarted.app.user_data[101][c.UD_NAME] == "Scenario Client One"
        assert "Отменено автозаписей: 2" in rendered(restarted)
        await restarted.send(data="recurring_pause:new")
        assert c.UD_PAUSE_DRAFT not in restarted.app.user_data[101]
        await restarted.send(data="recurring_pause:back")
        assert restarted.request.calls[-1]["parameters"]["reply_markup"] == bot_keyboards.main_menu_keyboard(101).to_dict()
    assert len(ui.scenario.calendar.writes) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["restart", "main-menu", "discard", "expiry", "other-client"])
async def test_unconfirmed_or_foreign_draft_cannot_release_dates(pause_ui, interrupt):
    ui = pause_ui
    await seed(ui)
    async with ui.application() as app:
        confirmation = await preview(ui, app)
        if interrupt == "main-menu":
            await app.send("/start")
            assert c.UD_PAUSE_DRAFT not in app.app.user_data[101]
        elif interrupt == "discard":
            await app.send(data="recurring_pause:back")
        elif interrupt == "expiry":
            app.app.user_data[101][c.UD_PAUSE_DRAFT]["expires"] = 0
        if interrupt != "restart":
            await app.send(data=confirmation, user_id=202 if interrupt == "other-client" else 101)
        assert app.scheduler.pauses.status(101) is None
    if interrupt == "restart":
        async with ui.application() as restarted:
            await restarted.send(data=confirmation)
            assert restarted.scheduler.pauses.status(101) is None
    assert len(ui.scenario.calendar.writes) == 3


@pytest.mark.asyncio
async def test_partial_release_can_retry_same_intent_after_restart_without_repeating_success(pause_ui):
    ui = pause_ui
    await seed(ui)

    async def outage(event_id, _body):
        if event_id == "automatic-third":
            raise CalendarServiceError("Synthetic temporary failure")

    ui.scenario.calendar.before_write = outage
    async with ui.application() as app:
        await app.send(data=await preview(ui, app))
        saved = app.scheduler.pauses.status(101)
        assert (saved["cancelled"], saved["remaining"], saved["phase"]) == (1, 1, "releasing")
        buttons = app.request.calls[-1]['parameters']['reply_markup']['inline_keyboard']
        assert any(b.get('callback_data') == 'recurring_pause:status' and b['text'] == 'Проверить завершение'
                   for row in buttons for b in row)
        retry = app.button("recurring_pause:retry:")
        assert len(retry.encode()) <= 64
        assert "Ещё проверяются: 1" in rendered(app)
    ui.scenario.calendar.before_write = None
    ui.now[0] += dt.timedelta(seconds=31)
    async with ui.application() as restarted:
        await restarted.send(data=retry, user_id=202)
        assert restarted.scheduler.pauses.status(101)["remaining"] == 1
        await restarted.send(data="recurring_pause:retry:" + "0" * 32)
        assert restarted.scheduler.pauses.status(101)["remaining"] == 1
        await restarted.send(data=retry)
        saved = restarted.scheduler.pauses.status(101)
        assert (saved["cancelled"], saved["remaining"], saved["phase"]) == (2, 0, "active")
        await restarted.send(data=retry)
    assert [event_id for event_id, _ in ui.scenario.calendar.writes[3:]] == ["automatic-second", "automatic-third"]


@pytest.mark.asyncio
async def test_error_after_durable_apply_reports_saved_status_not_rollback(pause_ui, monkeypatch):
    ui = pause_ui
    await seed(ui)
    async with ui.application() as app:
        confirmation = await preview(ui, app)
        original = app.scheduler.apply_recurring_pause

        async def lost_result(*args):
            await original(*args)
            raise SQLAlchemyError("Synthetic failure after durable result")

        monkeypatch.setattr(app.scheduler, "apply_recurring_pause", lost_result)
        app.request.calls.clear()
        await app.send(data=confirmation)
        assert app.scheduler.pauses.status(101)["cancelled"] == 2
        assert "Пауза включена" in rendered(app)
        assert "Отменено автозаписей: 2" in rendered(app)
        assert "Не удалось" not in rendered(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("barrier", ["group", "blocked", "pending", "deleted"])
async def test_registered_guards_block_old_confirmation_and_cold_status(pause_ui, barrier):
    ui = pause_ui
    await seed(ui)
    options = {}
    async with ui.application() as app:
        confirmation = await preview(ui, app)
        with ui.scenario.db.get_session() as session:
            if barrier == "group":
                options.update(chat_id=-12345, chat_type="group")
            elif barrier == "blocked":
                UserAccessRepository(session).set_blocked(101, True, expected=False, actor=1001)
            elif barrier == "pending":
                session.add(PendingReschedule(chat_id=101, payload="{}"))
                session.commit()
            else:
                session.delete(session.get(Client, 101))
                session.commit()
        requests = len(ui.scenario.calendar.requests)
        await app.send(data=confirmation, **options)
        assert app.scheduler.pauses.status(101) is None
    async with ui.application() as restarted:
        await restarted.send(data="recurring_pause:status", **options)
        assert c.UD_PAUSE_DRAFT not in restarted.app.user_data.get(101, {})
    assert len(ui.scenario.calendar.requests) == requests
    assert len(ui.scenario.calendar.writes) == 3


@pytest.mark.asyncio
async def test_invalid_date_and_changed_preview_never_start_pause(pause_ui):
    ui = pause_ui
    await seed(ui)
    async with ui.application() as app:
        await app.send("/pause")
        for value in ("tomorrow", "31.02.2030", ui.scenario.calendar.today.strftime("%d.%m.%Y"),
                      (ui.scenario.calendar.today + dt.timedelta(days=366)).strftime("%d.%m.%Y")):
            await app.send(value)
            assert app.app.user_data[101][c.UD_PAUSE_DRAFT]["phase"] == "date"
        confirmation = await preview(ui, app)
        # A real intervening Calendar version change invalidates the listed intent.
        ui.scenario.calendar.events["automatic-second"]["etag"] = '"another-writer"'
        await app.send(data=confirmation)
        assert app.scheduler.pauses.status(101) is None
        assert app.state() is State.CHOOSING
    assert len(ui.scenario.calendar.writes) == 3


@pytest.mark.asyncio
async def test_individually_moved_automatic_meeting_is_listed_and_preserved(pause_ui):
    ui = pause_ui
    await seed(ui)
    destination = ui.scenario.calendar.add_slot("moved-manual", days=10)
    source = await calendar.get_event("automatic-second")
    moved = await ui.scenario.reschedule.start(101, source, ui.scenario.calendar.slot(destination))
    assert moved.status == "success"
    preserved = deepcopy(ui.scenario.calendar.events["moved-manual"])
    baseline = len(ui.scenario.calendar.writes)
    async with ui.application() as app:
        confirmation = await preview(ui, app)
        draft = app.app.user_data[101][c.UD_PAUSE_DRAFT]["preview"]
        assert [item["id"] for item in draft["targets"]] == ["automatic-third"]
        assert {item["id"] for item in draft["preserved"]} == {"manual-first", "moved-manual"}
        assert (ui.scenario.calendar.today + dt.timedelta(days=10)).strftime("%d.%m.%Y") in rendered(app)
        await app.send(data=confirmation)
    assert ui.scenario.calendar.events["moved-manual"] == preserved
    assert [event_id for event_id, _ in ui.scenario.calendar.writes[baseline:]] == ["automatic-third"]


@pytest.mark.asyncio
async def test_expired_releasing_operation_requires_readonly_finalization_before_new_pause(pause_ui):
    ui = pause_ui
    await seed(ui)

    async def outage(_event_id, _body):
        raise CalendarServiceError("Synthetic temporary failure")

    ui.scenario.calendar.before_write = outage
    async with ui.application() as app:
        await app.send(data=await preview(ui, app))
        retry = app.button("recurring_pause:retry:")
    ui.scenario.calendar.before_write = None
    ui.now[0] += dt.timedelta(days=21)
    baseline = len(ui.scenario.calendar.requests)
    async with ui.application() as restarted:
        await restarted.send(data="recurring_pause:new")
        assert c.UD_PAUSE_DRAFT not in restarted.app.user_data[101]
        assert restarted.button("recurring_pause:retry:") == retry
        assert "Проверить незавершённую операцию" in str(restarted.request.calls[-1]["parameters"])
        await restarted.send(data=retry)
        saved = restarted.scheduler.pauses.status(101)
        assert (saved["phase"], saved["remaining"], saved["review_count"], saved["is_active"]) == ("review", 0, 2, False)
        await restarted.send(data=restarted.button("recurring_pause:new"))
        assert restarted.app.user_data[101][c.UD_PAUSE_DRAFT]["phase"] == "date"
    assert len(ui.scenario.calendar.requests) == baseline
    assert len(ui.scenario.calendar.writes) == 3
