"""Offline PTB dialogs with real waitlist/SQLite; no live APIs or polling."""

from contextlib import asynccontextmanager
import inspect
from types import SimpleNamespace

import pytest
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import texts
from appointment_bot.access_control import UserAccessRepository, build_access_handler
from appointment_bot.containers import Container
from appointment_bot.database_models import Client, PendingReschedule
from appointment_bot.handlers import booking_handlers, constants as c, reschedule_handlers, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler
from appointment_bot.notifications import NotificationService
from appointment_bot.waitlist import WaitlistService
from test_menu_scenarios import BOT_USER, OfflineTelegramRequest


@pytest.fixture
def waitlist_ui(booking_scenario):
    scenario = booking_scenario
    now = [1_800_000_000]
    notifications = NotificationService(scenario.db, clock=lambda: now[0])
    service = WaitlistService(scenario.db, scenario.booking, notifications, clock=lambda: now[0])
    container = Container()
    container.db.override(scenario.db)
    container.booking_service.override(scenario.booking)
    original_functions = {name: value for name, value in vars(booking_handlers).items() if inspect.isfunction(value)}
    container.wire(modules=[booking_handlers])

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=scenario.db, di_container=container, waitlist=service)
        conversation = build_conversation_handler()
        app.add_handler(build_access_handler(scenario.db), group=-100)
        app.add_handler(reschedule_handlers.build_pending_reschedule_guard(scenario.db), group=-90)
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))

        async def error_handler(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(error_handler)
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
                payload["callback_query"] = {"id": f"waitlist-{sequence}", "chat_instance": "offline",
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
            yield SimpleNamespace(app=app, send=send, button=button, request=request,
                                  state=lambda: conversation._conversations.get((101, 101)))
        assert errors == []

    try:
        yield SimpleNamespace(application=application, service=service, scenario=scenario, now=now)
    finally:
        container.unwire()
        for name, function in original_functions.items():
            setattr(booking_handlers, name, function)


async def preview(app, *, day=0):
    await app.send(data="waitlist:edit")
    await app.send(data=app.button(f"waitlist:day_{day}:"))
    await app.send(data=app.button("waitlist:next:"))
    await app.send("09:00-18:00")
    return app.button("waitlist:confirm:")


@pytest.mark.asyncio
async def test_waitlist_draft_confirm_once_and_active_screen_survives_restart(waitlist_ui):
    ui = waitlist_ui
    async with ui.application() as app:
        await app.send("/waitlist")
        await app.send(data=app.button("waitlist:edit"))
        await app.send(data=app.button("waitlist:next:"))
        assert app.app.user_data[101][c.UD_WAITLIST_DRAFT]["phase"] == "days"
        await app.send(data=app.button("waitlist:day_1:"))
        await app.send(data=app.button("waitlist:next:"))
        for invalid in ("23:00-01:00", "09:60-18:00", "24:00-24:00"):
            await app.send(invalid)
            assert app.app.user_data[101][c.UD_WAITLIST_DRAFT]["phase"] == "time"
        await app.send("09:30–18:00")
        assert ui.service.get(101) is None
        confirmation = app.button("waitlist:confirm:")
        await app.send(data=confirmation)
        saved = ui.service.get(101)
        assert (saved["weekdays"], saved["start_minute"], saved["end_minute"]) == ((1,), 570, 1080)
        assert saved["expires_at"] == ui.now[0] + 30 * 86400
        await app.send(data=confirmation)
        assert ui.service.get(101) == saved
    async with ui.application() as restarted:
        await restarted.send(data="waitlist:open")
        assert restarted.app.user_data[101][c.UD_NAME] == "Scenario Client One"
        assert restarted.button("waitlist:off:") == f"waitlist:off:{saved['generation']}"
        assert len(restarted.button("waitlist:off:").encode()) <= 64
        await restarted.send(data=restarted.button("waitlist:off:"))
        assert ui.service.get(101) is None
    assert ui.scenario.calendar.requests == []
    assert ui.scenario.calendar.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["restart", "main-menu", "discard", "expiry"])
async def test_old_or_abandoned_draft_never_replaces_existing_preferences(waitlist_ui, interrupt):
    ui = waitlist_ui
    saved = ui.service.subscribe(101, [2], 600, 1020)
    async with ui.application() as app:
        confirmation = await preview(app)
        assert ui.service.get(101) == saved
        if interrupt == "main-menu":
            await app.send("/start")
            assert c.UD_WAITLIST_DRAFT not in app.app.user_data[101]
        elif interrupt == "discard":
            await app.send(data=app.button("waitlist:discard:"))
        elif interrupt == "expiry":
            app.app.user_data[101][c.UD_WAITLIST_DRAFT]["expires"] = 0
        if interrupt != "restart":
            await app.send(data=confirmation)
    if interrupt == "restart":
        async with ui.application() as restarted:
            await restarted.send(data=confirmation)
    assert ui.service.get(101) == saved
    assert ui.scenario.calendar.writes == []


@pytest.mark.asyncio
async def test_stale_off_cannot_disable_new_generation_or_another_client(waitlist_ui):
    ui = waitlist_ui
    old = ui.service.subscribe(101, [0], 540, 1080)
    current = ui.service.subscribe(101, [4], 600, 1140)
    other = ui.service.subscribe(202, [1], 540, 900)
    async with ui.application() as app:
        await app.send(data=f"waitlist:off:{old['generation']}")
        assert ui.service.get(101) == current
        await app.send(data=f"waitlist:off:{current['generation']}", user_id=202)
        assert ui.service.get(101) == current
        assert ui.service.get(202) == other


@pytest.mark.asyncio
@pytest.mark.parametrize("barrier", ["group", "blocked", "pending", "deleted"])
async def test_guards_precede_cold_waitlist_offer_and_preferences(waitlist_ui, barrier):
    ui = waitlist_ui
    saved = ui.service.subscribe(101, [0], 540, 1080)
    options = {}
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
    async with ui.application() as app:
        for data in ("waitlist:edit", "waitlist:book", f"waitlist:off:{saved['generation']}"):
            await app.send(data=data, **options)
        assert c.UD_WAITLIST_DRAFT not in app.app.user_data.get(101, {})
    assert ui.service.get(101) == saved
    assert ui.scenario.calendar.requests == []


@pytest.mark.asyncio
async def test_offer_reopens_real_picker_and_empty_dates_link_to_waitlist(waitlist_ui):
    ui = waitlist_ui
    async with ui.application() as app:
        await app.send(data="waitlist:book")
        assert app.state() is State.CHOOSING
        assert app.button("waitlist:open") == "waitlist:open"
        await app.send(data=app.button("waitlist:open"))
        assert ui.service.get(101) is None
    ui.scenario.calendar.add_slot("free", days=2)
    async with ui.application() as restarted:
        await restarted.send(data="waitlist:book")
        assert restarted.state() is State.DATE
        assert restarted.button("select_date:").startswith("select_date:")
    assert ui.scenario.calendar.writes == []


def current_screen(app):
    """Read the current rendered screen, not a matching button from its history."""
    return next(call["parameters"] for call in reversed(app.request.calls)
                if "inline_keyboard" in call["parameters"].get("reply_markup", {}))


async def reach_setup_stage(app, stage):
    await app.send(data="waitlist:edit")
    assert "Шаг 1 из 3" in current_screen(app)["text"]
    if stage != "days":
        await app.send(data=app.button("waitlist:days_weekdays:"))
        await app.send(data=app.button("waitlist:next:"))
        assert "Шаг 2 из 3" in current_screen(app)["text"]
    if stage == "manual":
        await app.send(data=app.button("waitlist:custom:"))
    elif stage == "confirm":
        await app.send(data=app.button("waitlist:slot_morning:"))
        assert "Шаг 3 из 3" in current_screen(app)["text"]
    assert app.state() is State.WAITLIST_CONFIG


@pytest.mark.asyncio
@pytest.mark.parametrize("preset,expected,initial", [
    ("weekdays", [0, 1, 2, 3, 4], 6),
    ("weekend", [5, 6], 2),
    ("everyday", [0, 1, 2, 3, 4, 5, 6], 4),
])
async def test_day_presets_replace_selection_and_allow_individual_toggles(waitlist_ui, preset, expected, initial):
    async with waitlist_ui.application() as app:
        await reach_setup_stage(app, "days")
        await app.send(data=app.button(f"waitlist:day_{initial}:"))
        await app.send(data=app.button(f"waitlist:days_{preset}:"))
        draft = app.app.user_data[101][c.UD_WAITLIST_DRAFT]
        assert draft["weekdays"] == expected
        day = expected[0]
        await app.send(data=app.button(f"waitlist:day_{day}:"))
        assert sorted(draft["weekdays"]) == expected[1:]
        await app.send(data=app.button(f"waitlist:day_{day}:"))
        assert sorted(draft["weekdays"]) == expected
        labels = [item["text"] for row in current_screen(app)["reply_markup"]["inline_keyboard"] for item in row]
        assert "Отменить настройку" in labels
        assert waitlist_ui.service.get(101) is None
    assert waitlist_ui.scenario.calendar.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("preset,start,end,label", [
    ("any", 0, 1440, "Любое время (00:00–24:00)"),
    ("morning", 540, 720, "09:00–12:00"),
    ("afternoon", 720, 1020, "12:00–17:00"),
    ("evening", 1020, 1260, "17:00–21:00"),
])
async def test_time_presets_require_confirmation_and_render_saved_status(waitlist_ui, preset, start, end, label):
    async with waitlist_ui.application() as app:
        await reach_setup_stage(app, "time")
        await app.send(data=app.button(f"waitlist:slot_{preset}:"))
        draft = app.app.user_data[101][c.UD_WAITLIST_DRAFT]
        assert (draft["phase"], draft["start"], draft["end"]) == ("confirm", start, end)
        assert waitlist_ui.service.get(101) is None
        text = current_screen(app)["text"]
        assert "Шаг 3 из 3" in text and f"Время: {label}" in text
        assert "уведомление не бронирует встречу" in text
        await app.send(data=app.button("waitlist:confirm:"))
        saved = waitlist_ui.service.get(101)
        assert (saved["weekdays"], saved["start_minute"], saved["end_minute"]) == ((0, 1, 2, 3, 4), start, end)
        assert app.state() is State.CHOOSING
        assert c.UD_WAITLIST_DRAFT not in app.app.user_data[101]
        text = current_screen(app)["text"]
        assert "✅ Уведомления включены" in text
        assert f"Время: {label}" in text and "Дни: Пн, Вт, Ср, Чт, Пт" in text and "До: " in text
    assert waitlist_ui.scenario.calendar.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["9:00 - 18:00", "9–18", "с 9 до 18"])
async def test_familiar_typed_ranges_work_directly_from_time_options(waitlist_ui, text):
    async with waitlist_ui.application() as app:
        await reach_setup_stage(app, "time")
        await app.send(text)
        draft = app.app.user_data[101][c.UD_WAITLIST_DRAFT]
        assert (draft["phase"], draft["start"], draft["end"]) == ("confirm", 540, 1080)
        assert "Время: 09:00–18:00" in current_screen(app)["text"]
        assert waitlist_ui.service.get(101) is None
    assert waitlist_ui.scenario.calendar.requests == []


@pytest.mark.asyncio
async def test_editing_keeps_existing_hours_and_changes_days_only_after_confirmation(waitlist_ui):
    saved = waitlist_ui.service.subscribe(101, [2], 615, 1095)
    async with waitlist_ui.application() as app:
        await app.send(data="waitlist:edit")
        draft = app.app.user_data[101][c.UD_WAITLIST_DRAFT]
        assert (draft["weekdays"], draft["start"], draft["end"]) == ([2], 615, 1095)
        await app.send(data=app.button("waitlist:next:"))
        assert "Оставить 10:15–18:15" in str(current_screen(app)["reply_markup"])
        await app.send(data=app.button("waitlist:keep_time:"))
        assert draft["phase"] == "confirm"
        await app.send(data=app.button("waitlist:days:"))
        assert draft["phase"] == "days"
        await app.send(data=app.button("waitlist:days_weekend:"))
        await app.send(data=app.button("waitlist:next:"))
        await app.send(data=app.button("waitlist:keep_time:"))
        assert waitlist_ui.service.get(101) == saved
        await app.send(data=app.button("waitlist:confirm:"))
        changed = waitlist_ui.service.get(101)
        assert (changed["weekdays"], changed["start_minute"], changed["end_minute"]) == ((5, 6), 615, 1095)
        assert changed["generation"] != saved["generation"]
    assert waitlist_ui.scenario.calendar.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["days", "time", "manual", "confirm"])
async def test_cancel_command_and_buttons_abandon_every_setup_stage_without_changing_active_settings(waitlist_ui, stage):
    saved = waitlist_ui.service.subscribe(101, [2], 615, 1095)
    for cancel in ("/cancel", "discard", texts.CANCEL_ACTION_TEXT):
        async with waitlist_ui.application() as app:
            await reach_setup_stage(app, stage)
            old_button = app.button("waitlist:discard:")
            if cancel == "discard":
                await app.send(data=old_button)
            else:
                await app.send(cancel)
            assert app.state() is State.CHOOSING
            assert c.UD_WAITLIST_DRAFT not in app.app.user_data[101]
            assert "Настройка отменена." in current_screen(app)["text"]
            assert "Время: 10:15–18:15" in current_screen(app)["text"]
            await app.send(data=old_button)
            assert waitlist_ui.service.get(101) == saved
    assert waitlist_ui.scenario.calendar.requests == []


@pytest.mark.asyncio
async def test_back_traverses_confirmation_options_days_and_status_with_manual_detour(waitlist_ui):
    async with waitlist_ui.application() as app:
        await reach_setup_stage(app, "manual")
        draft = app.app.user_data[101][c.UD_WAITLIST_DRAFT]
        assert draft["phase"] == "time" and draft["manual"] is True
        await app.send(data=app.button("waitlist:presets:"))
        assert draft["phase"] == "time" and draft["manual"] is False
        await app.send(data=app.button("waitlist:custom:"))
        await app.send(texts.BACK_BUTTON_TEXT)
        assert draft["phase"] == "time" and draft["manual"] is False
        await app.send(data=app.button("waitlist:slot_evening:"))
        await app.send(texts.BACK_BUTTON_TEXT)
        assert draft["phase"] == "time" and "Шаг 2 из 3" in current_screen(app)["text"]
        assert (draft["start"], draft["end"]) == (1020, 1260)
        await app.send(texts.BACK_BUTTON_TEXT)
        assert draft["phase"] == "days" and "Шаг 1 из 3" in current_screen(app)["text"]
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state() is State.CHOOSING
        assert c.UD_WAITLIST_DRAFT not in app.app.user_data[101]
        assert "уведомления о свободном времени выключены" in current_screen(app)["text"]
        assert waitlist_ui.service.get(101) is None
    assert waitlist_ui.scenario.calendar.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["days", "time", "manual", "confirm"])
async def test_real_my_appointments_button_leaves_each_waitlist_stage(waitlist_ui, stage):
    saved = waitlist_ui.service.subscribe(101, [2], 615, 1095)
    async with waitlist_ui.application() as app:
        await reach_setup_stage(app, stage)
        await app.send(texts.VIEW_SESSIONS_TEXT)
        assert app.state() is State.VIEWING_APPOINTMENTS
        assert c.UD_WAITLIST_DRAFT not in app.app.user_data[101]
        assert current_screen(app)["text"].startswith(texts.VIEW_SESSIONS_TEXT)
        assert app.button("my_appointments:menu:")
        assert waitlist_ui.service.get(101) == saved
    # This executes the real appointment reader through an in-memory HTTP server.
    # No handler/business success is stubbed and no real Calendar is contacted.
    assert waitlist_ui.scenario.calendar.requests
    assert all(method == "GET" for method, _, _ in waitlist_ui.scenario.calendar.requests)
    assert waitlist_ui.scenario.calendar.writes == []


@pytest.mark.asyncio
async def test_old_time_option_and_confirmation_cannot_overwrite_a_newer_draft(waitlist_ui):
    saved = waitlist_ui.service.subscribe(101, [2], 615, 1095)
    async with waitlist_ui.application() as app:
        await reach_setup_stage(app, "time")
        old_option = app.button("waitlist:slot_evening:")
        await app.send(data=app.button("waitlist:custom:"))
        draft = app.app.user_data[101][c.UD_WAITLIST_DRAFT]
        current = dict(draft)
        await app.send(data=old_option)
        assert draft == current
        await app.send("9–18")
        old_confirmation = app.button("waitlist:confirm:")
        await app.send(texts.BACK_BUTTON_TEXT)
        await app.send(data=old_confirmation)
        assert draft["phase"] == "time" and waitlist_ui.service.get(101) == saved
        await app.send("с 10 до 19")
        text_confirmation = app.button("waitlist:confirm:")
        await app.send(data=old_confirmation)
        assert (draft["phase"], draft["start"], draft["end"]) == ("confirm", 600, 1140)
        assert waitlist_ui.service.get(101) == saved
        await app.send(data=app.button("waitlist:time:"))
        await app.send(data=app.button("waitlist:slot_afternoon:"))
        confirmation = app.button("waitlist:confirm:")
        await app.send(data=confirmation)
        changed = waitlist_ui.service.get(101)
        assert (changed["start_minute"], changed["end_minute"]) == (720, 1020)
        assert changed["generation"] != saved["generation"]
        await app.send(data=old_confirmation)
        await app.send(data=text_confirmation)
        await app.send(data=confirmation)
        assert waitlist_ui.service.get(101) == changed
    assert waitlist_ui.scenario.calendar.requests == []
