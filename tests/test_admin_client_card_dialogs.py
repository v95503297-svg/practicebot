"""Real offline routes/SQLite/card reads; only administrator mutation boundaries are mocked."""

from contextlib import asynccontextmanager
import asyncio
import json
import secrets
from copy import deepcopy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update

from appointment_bot import appointment_history, attendance, client_card, google_calendar_services as calendar, meeting_history
from appointment_bot.database_models import BlockedUser, Client, NotificationOutbox, PendingReschedule, RecurringBooking, RecurringPause
from appointment_bot.notifications import NotificationService
from appointment_bot.handlers import admin_panel_handlers as panel, constants as c
from appointment_bot.handlers.states import State
from test_admin_client_search import ADMIN, OTHER_ADMIN, button, callbacks, latest_output, search, search_ui, visible_ids  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


@pytest.fixture
def card_ui(search_ui, monkeypatch, mocker):
    gateway = search_ui.calendar
    for event_id, days, owner, title in [
        ("owned-session", 2, 3006, "Клиент записан (Алексей Волков)"),
        ("foreign-same-name", 3, 3007, "Клиент записан (Алексей Волков)"),
        ("alter-same-name", 4, 3006, "Alter: Алексей Волков"),
        ("past-session", -2, 3006, "Клиент записан (Алексей Волков)"),
    ]:
        gateway.add_slot(event_id, days=days)
        gateway.events[event_id].update(summary=title, description="PRIVATE_DESCRIPTION_MUST_NOT_RENDER")
        gateway.events[event_id]["extendedProperties"]["private"] = {"telegram_chat_id": str(owner), "booking_origin": "recurring"}
    destination = gateway.add_slot("new-time", days=5, hour=14)
    source = deepcopy(gateway.events["owned-session"])
    with search_ui.db.get_session() as session:
        session.add(RecurringBooking(chat_id=3006, day_of_week=dt.datetime.fromisoformat(source["start"]["dateTime"]).weekday(), time="12:00"))
        session.commit()
    card_load = mocker.spy(client_card, "load")

    @asynccontextmanager
    async def application():
        async with search_ui.application() as app:
            app.cancel = AsyncMock(return_value={"cancelled": True, "client_notification_key": "synthetic-client-cancel"})
            app.move = AsyncMock(return_value={"status": "success", "message": "✅ Встреча перенесена", "client_notification_key": "synthetic-client-move"})
            monkeypatch.setattr(app.scheduler, "admin_cancel_appointment", app.cancel, raising=False)
            monkeypatch.setattr(app.scheduler, "admin_reschedule_appointment", app.move, raising=False)
            yield app

    return SimpleNamespace(application=application, db=search_ui.db, calendar=gateway, source=source,
                           destination=destination, card_load=card_load)


async def open_card(app, client_id=3006):
    await search(app, "Алексей")
    await app.send(data=button(app, "admin_clients:search_page:", page=1))
    entry = next(value for value in callbacks(app) if value.startswith("admin_card:open:") and value.endswith(f":{client_id}"))
    await app.send(data=entry)
    assert app.state() is State.ADMIN_CLIENT_CARD
    return entry


async def open_schedule_card(ui, app, monkeypatch, event_id="owned-session", *, direct=True, page=0):
    from appointment_bot import attendance, therapist_schedule
    from appointment_bot.session_links import ClientSessionLinkService
    from appointment_bot.handlers import admin_week_handlers as weeks
    from test_admin_week_handlers import update

    app.app.bot_data["attendance_service"] = attendance.AttendanceService(ui.db)
    app.app.bot_data["session_link_service"] = ClientSessionLinkService(ui.db)
    monkeypatch.setattr(therapist_schedule, "list_events", AsyncMock(
        side_effect=lambda *_a, **_kw: deepcopy(list(ui.calendar.events.values()))))
    day = dt.datetime.fromisoformat(ui.calendar.events[event_id]["start"]["dateTime"]).date()
    await app.send("/admin")
    await app.send(panel.DATE)
    await app.send(day.strftime("%d.%m.%Y"))
    if not direct or page:
        # Render the same day reached through weekly navigation, preserving its page.
        context = SimpleNamespace(user_data=app.app.user_data[ADMIN], bot_data=app.app.bot_data)
        message = update(message_id=1000)
        message.effective_message.reply_text.return_value = SimpleNamespace(message_id=1000)
        await weeks.show_day(message, context, day, page=page, direct=direct)
    view = app.app.user_data[ADMIN][c.UD_ADMIN_WEEK]
    route = {"day": day, "page": view["page"], "direct": direct, "event_id": event_id}
    action = next(action for action, value in view["actions"].items() if value == event_id)
    await send_bound_callback(app, f"admin_week:{action}:{view['token']}", view["message_id"])
    return route


async def send_bound_callback(app, data, message_id):
    user = {"id": ADMIN, "is_bot": False, "first_name": "Synthetic therapist"}
    payload = {"update_id": 9999, "callback_query": {
        "id": "bound-schedule", "chat_instance": "offline", "from": user, "data": data,
        "message": {"message_id": message_id, "date": 1, "has_protected_content": True,
                    "chat": {"id": ADMIN, "type": "private"},
                    "from": {"id": 123, "is_bot": True, "first_name": "Offline bot"}},
    }}
    await app.app.process_update(Update.de_json(payload, app.app.bot))


@pytest.mark.asyncio
@pytest.mark.parametrize("action,back", [
    ("goals", "therapy_goals:exit:"), ("practices", "therapy_practices:exit:"),
    ("history", "meeting_history:exit:"), ("link", "admin_link:card:"),
    ("book", "admin_book:list:"), ("archive", "admin_archive:card:"),
])
async def test_schedule_summary_and_nested_sections_preserve_day_origin(card_ui, monkeypatch, action, back):
    with card_ui.db.get_session() as session, session.begin():
        meeting_history.ensure_profile(session, 3006)
    async with card_ui.application() as app:
        route = await open_schedule_card(card_ui, app, monkeypatch, direct=False)
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["client"]["chat_id"] == 3006
        assert "Ближайшая:" in latest_output(app)["text"]
        assert "PRIVATE_DESCRIPTION" not in latest_output(app)["text"]
        await app.send(data=button(app, f"admin_card:{action}:"))
        await app.send(data=button(app, back))
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["return_schedule"] == route
        await app.send(data=button(app, "admin_card:list:"))
        view = app.app.user_data[ADMIN][c.UD_ADMIN_WEEK]
        assert view["page"] == route["page"] and view["direct"] is False
        assert dt.date.fromisoformat(view["week_start"]) + dt.timedelta(days=view["day"]) == route["day"]
        assert button(app, "admin_week:overview:")
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
async def test_schedule_summary_attendance_back_and_original_day_page(card_ui, monkeypatch):
    # Nine appointments without gaps create a second page. No real writes.
    source = deepcopy(card_ui.calendar.events["owned-session"])
    for index in range(8):
        item = deepcopy(source)
        item["id"] = f"earlier-{index}"
        card_ui.calendar.events[item["id"]] = item
    async with card_ui.application() as app:
        route = await open_schedule_card(card_ui, app, monkeypatch, page=1)
        assert route["page"] == 1
        await app.send(data=button(app, "admin_card:attendance:"))
        assert "ещё не закончилось" in latest_output(app)["text"]
        await send_bound_callback(app, button(app, "admin_attendance:back:"),
                                  app.app.user_data[ADMIN][c.UD_ADMIN_ATTENDANCE]["message_id"])
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["return_schedule"] == route
        await app.send(data=button(app, "admin_card:list:"))
        view = app.app.user_data[ADMIN][c.UD_ADMIN_WEEK]
        assert view["page"] == 1 and view["direct"] is True
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["calendar", "profile"])
async def test_schedule_summary_retry_rechecks_client_and_preserves_origin(card_ui, monkeypatch, failure):
    from appointment_bot.repositories import DatabaseOperationError

    unavailable = True
    read_event, check_access = attendance.calendar.get_event, client_card.check_access

    async def reading(*args, **kwargs):
        if unavailable:
            raise calendar.CalendarServiceError("PRIVATE_CALENDAR_FAILURE")
        return await read_event(*args, **kwargs)

    def checking(*args, **kwargs):
        if unavailable:
            raise DatabaseOperationError("PRIVATE_PROFILE_FAILURE")
        return check_access(*args, **kwargs)

    monkeypatch.setattr(attendance.calendar if failure == "calendar" else client_card,
                        "get_event" if failure == "calendar" else "check_access",
                        reading if failure == "calendar" else checking)
    async with card_ui.application() as app:
        route = await open_schedule_card(card_ui, app, monkeypatch, direct=False)
        data = app.app.user_data[ADMIN][c.UD_ADMIN_ATTENDANCE]
        first_retry = button(app, "admin_attendance:view:")
        await send_bound_callback(app, first_retry, data["message_id"])
        retry = button(app, "admin_attendance:view:")
        assert retry != first_retry
        card_ui.card_load.assert_not_awaited()
        assert "PRIVATE_CALENDAR_FAILURE" not in str(app.request.calls)
        assert "PRIVATE_PROFILE_FAILURE" not in str(app.request.calls)

        # Same title, different explicit owner: retry must resolve the current ID.
        card_ui.calendar.events["owned-session"]["extendedProperties"]["private"]["telegram_chat_id"] = "3007"
        unavailable = False
        data = app.app.user_data[ADMIN][c.UD_ADMIN_ATTENDANCE]
        await send_bound_callback(app, retry, data["message_id"])
        assert app.state() is State.ADMIN_CLIENT_CARD
        card = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]
        assert card["client"]["chat_id"] == 3007
        assert card["return_schedule"] == route
        card_ui.card_load.assert_awaited_once()
        await send_bound_callback(app, retry, data["message_id"])
        card_ui.card_load.assert_awaited_once()
        await app.send(data=button(app, "admin_card:list:"))
        view = app.app.user_data[ADMIN][c.UD_ADMIN_WEEK]
        assert view["page"] == route["page"] and view["direct"] is False
        assert dt.date.fromisoformat(view["week_start"]) + dt.timedelta(days=view["day"]) == route["day"]
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["alter", "missing-owner", "missing-profile"])
async def test_schedule_summary_retry_never_guesses_changed_client_by_name(card_ui, monkeypatch, scenario):
    read_event = attendance.calendar.get_event
    monkeypatch.setattr(attendance.calendar, "get_event", AsyncMock(side_effect=calendar.CalendarServiceError("offline")))
    async with card_ui.application() as app:
        await open_schedule_card(card_ui, app, monkeypatch)
        event = card_ui.calendar.events["owned-session"]
        if scenario == "alter":
            event["summary"] = "Alter: Алексей Волков"
        elif scenario == "missing-owner":
            event["extendedProperties"]["private"].pop("telegram_chat_id")
        else:
            event["extendedProperties"]["private"]["telegram_chat_id"] = "99999"
        monkeypatch.setattr(attendance.calendar, "get_event", read_event)
        data = app.app.user_data[ADMIN][c.UD_ADMIN_ATTENDANCE]
        await send_bound_callback(app, button(app, "admin_attendance:view:"), data["message_id"])
        assert app.state() is State.ADMIN_PANEL
        assert c.UD_ADMIN_CLIENT_CARD not in app.app.user_data[ADMIN]
        assert button(app, "admin_attendance:back:")
        card_ui.card_load.assert_not_awaited()
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
async def test_attendance_retry_from_summary_stays_attendance_and_keeps_return(card_ui, monkeypatch):
    async with card_ui.application() as app:
        route = await open_schedule_card(card_ui, app, monkeypatch)
        read_event = attendance.calendar.get_event
        monkeypatch.setattr(attendance.calendar, "get_event", AsyncMock(side_effect=calendar.CalendarServiceError("offline")))
        await app.send(data=button(app, "admin_card:attendance:"))
        monkeypatch.setattr(attendance.calendar, "get_event", read_event)
        data = app.app.user_data[ADMIN][c.UD_ADMIN_ATTENDANCE]
        await send_bound_callback(app, button(app, "admin_attendance:view:"), data["message_id"])
        assert app.state() is State.ADMIN_PANEL
        assert "ещё не закончилось" in latest_output(app)["text"]
        card_ui.card_load.assert_awaited_once()
        data = app.app.user_data[ADMIN][c.UD_ADMIN_ATTENDANCE]
        await send_bound_callback(app, button(app, "admin_attendance:back:"), data["message_id"])
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["return_schedule"] == route
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["alter", "missing-owner", "missing-profile"])
async def test_unlinked_schedule_meeting_never_guesses_client_by_name(card_ui, monkeypatch, scenario):
    identity = "alter-same-name" if scenario == "alter" else "owned-session"
    if scenario == "missing-owner":
        card_ui.calendar.events[identity]["extendedProperties"]["private"].pop("telegram_chat_id")
    elif scenario == "missing-profile":
        card_ui.calendar.events[identity]["extendedProperties"]["private"]["telegram_chat_id"] = "99999"
    async with card_ui.application() as app:
        await open_schedule_card(card_ui, app, monkeypatch, identity)
        assert c.UD_ADMIN_CLIENT_CARD not in app.app.user_data[ADMIN]
        assert c.UD_ADMIN_ATTENDANCE in app.app.user_data[ADMIN]
        assert button(app, "admin_attendance:back:")
        card_ui.card_load.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [True, False])
@pytest.mark.parametrize("read_failed", [True, False])
async def test_delayed_summary_cannot_restore_menu_after_navigation(monkeypatch, entry, read_failed):
    from appointment_bot.admin_booking import AdminBookingRejected
    from appointment_bot.handlers import admin_client_card_handlers as cards, common_utils
    from test_admin_week_handlers import update
    import time

    data = {"client": {"chat_id": 101}, "token": "a" * 16, "expires": time.monotonic() + 60,
            "actions": {"card": None}, "return_schedule": {"day": dt.date(2030, 1, 7), "page": 0, "direct": True}}
    context = SimpleNamespace(user_data={c.UD_ADMIN_CLIENT_CARD: data}, bot_data={"db": object()})

    async def loading(*_args, **_kwargs):
        await asyncio.sleep(0)
        common_utils.clear_user_conversation_data(context)
        if read_failed:
            raise AdminBookingRejected("Synthetic profile changed")
        return {}

    monkeypatch.setattr(client_card, "load", loading)
    message = update(data=None if entry else "admin_card:card:" + data["token"])
    result = await (cards.begin_for_client(message, context, {"chat_id": 101}) if entry
                    else cards.handle_card(message, context))
    assert result is None and c.UD_ADMIN_CLIENT_CARD not in context.user_data
    message.effective_message.reply_text.assert_not_awaited()
    if message.callback_query:
        message.callback_query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_card_shows_short_therapy_titles_without_descriptions(card_ui):
    from appointment_bot import therapy_goals
    with card_ui.db.get_session() as session, session.begin():
        generation = meeting_history.ensure_profile(session, 3006).generation
    for kind, title in (("goals", "Научиться говорить о границах"), ("practices", "Записать наблюдения")):
        therapy_goals.save(card_ui.db, ADMIN, 3006, generation=generation, goal_id=secrets.token_hex(16),
            title=title, description="PRIVATE_THERAPY_DESCRIPTION", admin=True, kind=kind)
    async with card_ui.application() as app:
        await open_card(app)
        text = latest_output(app)["text"]
        assert "🎯 Цели терапии · 1\n• Научиться говорить о границах" in text
        assert "🌱 Между встречами · 1\n• Записать наблюдения" in text
        assert "PRIVATE_THERAPY_DESCRIPTION" not in str(app.request.calls)
        assert len(text.encode("utf-16-le")) // 2 < 4096


@pytest.mark.asyncio
async def test_schedule_summary_auxiliary_read_failure_keeps_safe_return(card_ui, monkeypatch):
    from appointment_bot import client_messages
    from appointment_bot.repositories import DatabaseOperationError

    def unavailable(*_args, **_kwargs):
        raise DatabaseOperationError("PRIVATE_DATABASE_ERROR")

    monkeypatch.setattr(client_messages, "latest_status", unavailable)
    async with card_ui.application() as app:
        route = await open_schedule_card(card_ui, app, monkeypatch)
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert "временно недоступна" in latest_output(app)["text"]
        assert "PRIVATE_DATABASE_ERROR" not in str(app.request.calls)
        await app.send(data=button(app, "admin_card:list:"))
        view = app.app.user_data[ADMIN][c.UD_ADMIN_WEEK]
        assert dt.date.fromisoformat(view["week_start"]) + dt.timedelta(days=view["day"]) == route["day"]
        assert not card_ui.calendar.writes


async def cancel_preview(app):
    await open_card(app)
    await app.send(data=button(app, "admin_card:cancel:"))
    await app.send(data=button(app, "admin_card:pick_0:"))
    return button(app, "admin_card:confirm_cancel:")


async def move_preview(app):
    await open_card(app)
    for action in ("move", "pick_0", "pick_0", "pick_0"):
        await app.send(data=button(app, f"admin_card:{action}:"))
    return button(app, "admin_card:confirm_move:")


async def interrupted_move(ui, app, client_id=3006):
    """Reach review through the real journal, without forging its payload."""
    source = deepcopy(ui.source)
    if client_id != 3006:
        with ui.db.get_session() as session:
            session.add(Client(chat_id=client_id, name="Тест терапевта"))
            session.commit()
        source["extendedProperties"]["private"]["telegram_chat_id"] = str(client_id)
        ui.calendar.events[source["id"]] = deepcopy(source)
    app.scheduler.booking_service.notifications = NotificationService(ui.db)
    ui.calendar.interrupt_after_write_id = ui.destination["id"]
    with pytest.raises(asyncio.CancelledError):
        await app.scheduler.rescheduling.start(client_id, source, ui.calendar.slot(ui.destination))
    ui.calendar.events[ui.destination["id"]]["summary"] = "External edit PRIVATE_DESCRIPTION"
    assert (await app.scheduler.rescheduling.resume(client_id)).status == "review"
    with ui.db.get_session() as session:
        booking = json.loads(session.get(PendingReschedule, client_id).payload)["booking"]
    ui.calendar.events[ui.destination["id"]] = {**deepcopy(booking), "id": ui.destination["id"], "etag": '"reviewable"'}
    ui.calendar.writes.clear()


@pytest.mark.asyncio
async def test_review_card_confirmation_is_one_use_private_and_keeps_calendar(card_ui):
    async with card_ui.application() as app:
        await interrupted_move(card_ui, app)
        actual = deepcopy(card_ui.calendar.events)
        await open_card(app)
        assert "требует проверки" in latest_output(app)["text"]
        assert not any(value.startswith("admin_card:book:") for value in callbacks(app))
        await app.send(data=button(app, "admin_card:review:"))
        confirmation = button(app, "admin_card:confirm_review:")
        assert "Календарь не изменится" in latest_output(app)["text"]
        assert "PRIVATE_DESCRIPTION" not in str(app.request.calls)
        for call in app.request.calls:
            if call["method"] == "sendMessage" and "Проверка встреч" in call["parameters"].get("text", ""):
                assert call["parameters"]["protect_content"] is True
        # Other administrators cannot consume someone else's user-data draft.
        await app.send(data=confirmation, user_id=OTHER_ADMIN)
        with card_ui.db.get_session() as session:
            assert session.get(PendingReschedule, 3006) is not None
        await app.send(data=confirmation)
        with card_ui.db.get_session() as session:
            assert session.get(PendingReschedule, 3006) is None
            count = session.query(NotificationOutbox).count()
        await app.send(data=confirmation)
        with card_ui.db.get_session() as session:
            assert session.query(NotificationOutbox).count() == count
        assert card_ui.calendar.events == actual and not card_ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["back", "stale"])
async def test_review_back_or_stale_calendar_does_not_release_guard(card_ui, action):
    async with card_ui.application() as app:
        await interrupted_move(card_ui, app)
        await open_card(app)
        await app.send(data=button(app, "admin_card:review:"))
        confirmation = button(app, "admin_card:confirm_review:")
        if action == "back":
            await app.send(data=button(app, "admin_card:card:"))
        else:
            card_ui.calendar.events[card_ui.source["id"]]["etag"] = '"later-edit"'
        await app.send(data=confirmation)
        with card_ui.db.get_session() as session:
            assert session.get(PendingReschedule, 3006) is not None
            assert not session.query(NotificationOutbox).filter(NotificationOutbox.key.like("operation-review:%")).count()
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
async def test_therapist_can_review_own_test_booking_without_broad_guard_bypass(card_ui):
    async with card_ui.application() as app:
        await interrupted_move(card_ui, app, ADMIN)
        await app.send("/admin")
        assert "ещё проверяется" in latest_output(app)["text"]
        await app.send("/review")
        assert any(call["parameters"].get("reply_markup", {}).get("remove_keyboard") for call in app.request.calls)
        assert app.state() is State.ADMIN_CLIENT_CARD
        await app.send(data=button(app, "admin_card:review:"))
        await app.send(data=button(app, "admin_card:confirm_review:"))
        with card_ui.db.get_session() as session:
            assert session.get(PendingReschedule, ADMIN) is None
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
async def test_card_uses_explicit_ownership_not_names_and_preserves_return_filter(card_ui):
    async with card_ui.application() as app:
        await open_card(app)
        card = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]
        assert [event["id"] for event in card["appointments"]] == ["owned-session"]
        text = latest_output(app)["text"]
        assert "Алексей Волков" in text and "Раз в неделю" in text
        assert "ID: 3006" in text and "@synthetic_5" in text and "Напоминания:" in text
        assert "PRIVATE_DESCRIPTION" not in text and "Alter" not in text
        assert "не подтверждает посещение" in text
        markup = latest_output(app)["reply_markup"]["inline_keyboard"]
        assert any(item.get("url") == "https://t.me/synthetic_5" for row in markup for item in row)
        assert latest_output(app).get("parse_mode") is None
        await app.send(data=button(app, "admin_card:list:"))
        assert app.state() is State.ADMIN_PANEL
        assert visible_ids(app) == {3006, 3007}
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Алексей"
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
async def test_card_groups_related_actions_and_places_single_return_last(card_ui):
    async with card_ui.application() as app:
        await open_card(app)
        rows = latest_output(app)["reply_markup"]["inline_keyboard"]
        groups = [[item["callback_data"].split(":")[1] if "callback_data" in item else "contact"
                   for item in row] for row in rows]
        assert groups == [["book", "regular"], ["move", "cancel"], ["link"], ["contact"], ["message"], ["goals", "practices"], ["reminders"], ["history", "archive"], ["list"]]
        actions = [action for group in groups for action in group]
        assert len(actions) == len(set(actions))
        assert set(app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["actions"]) == set(actions) - {"contact"}
        assert not any("Обновить" in item["text"] for row in rows for item in row)


@pytest.mark.asyncio
async def test_admin_reminder_intervals_are_independent_and_bound_to_current_profile(card_ui):
    from appointment_bot import session_reminder_preferences as preferences, texts
    from appointment_bot.database_models import MeetingHistoryProfile

    db, target = card_ui.db, 3006
    with db.get_session() as session, session.begin():
        meeting_history.ensure_profile(session, target)
    other = preferences.read(db, 3007)
    async with card_ui.application() as app:
        await open_card(app, target)
        async def click(action):
            await app.send(data=button(app, f"admin_card:{action}:"))
        await click("reminders")
        await click("rem_slot_2")
        await click("rem_minutes")
        assert texts.MSG_DUPLICATE_REMINDER in latest_output(app)["text"]
        await click("rem_more")
        await click("rem_hours_7")
        assert preferences.read(db, target)[:2] == (0.25, 7)
        await click("rem_slot_1")
        stale = button(app, "admin_card:rem_off:")
        await app.send(data=stale, user_id=3007)
        await app.send(data=stale, chat_id=-100, chat_type="group")
        assert preferences.read(db, target)[:2] == (0.25, 7)
        assert preferences.set_interval(db, target, 1, slot=1)
        await app.send(data=stale)
        assert "изменилась" in latest_output(app)["text"]
        assert preferences.read(db, target)[:2] == (1, 7)
        await click("rem_off")
        assert preferences.read(db, target)[:2] == (None, 7)
        await click("rem_slot_2")
        with db.get_session() as session, session.begin():
            session.get(MeetingHistoryProfile, target).generation = "b" * 32
        await click("rem_hours_3")
        assert "Профиль клиента изменился" in latest_output(app)["text"]
        assert preferences.read(db, target)[:2] == (None, 7)
        assert preferences.read(db, 3007) == other


@pytest.mark.asyncio
async def test_admin_therapy_reminders_use_client_clock_return_to_same_hub_and_bulk_off(card_ui):
    from appointment_bot import goal_reminders, session_reminder_preferences

    db, target = card_ui.db, 3006
    with db.get_session() as session, session.begin():
        meeting_history.ensure_profile(session, target)
        session.get(Client, target).timezone_name = "Europe/Berlin"
        meeting_history.ensure_profile(session, 3007)
    async with card_ui.application() as app:
        async def click(prefix):
            await app.send(data=button(app, prefix + ":"))
        await open_card(app)
        await click("admin_card:reminders")
        for kind, daily, mask, minute in (("goals", True, 127, 525), ("practices", False, 4, 1265)):
            await click("admin_card:rem_" + kind)
            prefix = "therapy_" + kind + ":"
            assert "Алексей Волков" in latest_output(app)["text"] and "Берлин" in latest_output(app)["text"]
            await click(prefix + ("daily" if daily else "schedule"))
            if not daily:
                await click(prefix + "day_2")
            await app.send(f"{minute // 60:02d}:{minute % 60:02d}")
            await click(prefix + "save_schedule")
            pref = goal_reminders.read_preference(db, target, kind=kind)
            assert (pref["mask"], pref["minute"], pref["zone"]) == (mask, minute, "Europe/Berlin")
            assert goal_reminders.read_preference(db, 3007, kind=kind)["mask"] == 0
            await click(prefix + "pref_back")
            assert app.state() is State.ADMIN_CLIENT_CARD and "Напоминания клиента" in latest_output(app)["text"]
            assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["return_query"] == "Алексей"
        assert card_ui.card_load.call_count == 1
        await click("admin_card:rem_disable")
        await click("admin_card:reminders")
        assert goal_reminders.read_preference(db, target)["mask"] == 127
        await click("admin_card:rem_disable")
        await click("admin_card:rem_confirm_off")
        assert "Все напоминания клиента выключены" in latest_output(app)["text"]
        for kind in ("goals", "practices"):
            assert goal_reminders.read_preference(db, target, kind=kind)["mask"] == 0
        target_pref = session_reminder_preferences.read(db, target)
        assert (target_pref.reminder_hours, target_pref.second_reminder_hours, target_pref.next_booking_hours) == (None, None, None)
        assert session_reminder_preferences.read(db, 3007).next_booking_hours == 24
        await click("admin_card:card")
        await click("admin_card:list")
        assert visible_ids(app) == {3006, 3007}


@pytest.mark.asyncio
async def test_appointment_action_uses_light_fresh_access_guard_without_reloading_card(card_ui, mocker):
    async with card_ui.application() as app:
        await open_card(app)
        access = mocker.spy(client_card, "check_access")
        full = mocker.spy(client_card, "snapshot")
        card_ui.card_load.reset_mock()
        await app.send(data=button(app, "admin_card:cancel:"))
        access.assert_called_once()
        assert access.call_args.args[1:3] == (ADMIN, 3006)
        assert access.call_args.args[3]["name"] == "Алексей Волков"
        full.assert_not_called()
        card_ui.card_load.assert_not_awaited()
        app.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_reads_meeting_added_after_card_open_without_reloading_client_card(card_ui, mocker):
    recent = mocker.spy(appointment_history, "recent")
    calendar_read = mocker.spy(calendar, "get_raw_user_appointments")
    async with card_ui.application() as app:
        await open_card(app)
        recent.assert_not_called()
        assert "history" not in app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]
        calendar_read.reset_mock()
        card_ui.card_load.reset_mock()
        event = deepcopy(card_ui.calendar.events.pop("past-session"))
        meeting_history.prepare(card_ui.db, "added-after-card-open", 3006, "cancelled", before=event,
                                reason="Заболел", actor="client")
        meeting_history.finish(card_ui.db, "added-after-card-open")

        await app.send(data=button(app, "admin_card:history:"))

        assert app.state() is State.MEETING_HISTORY
        assert "отменена" in str(latest_output(app)["reply_markup"])
        await app.send(data=button(app, "meeting_history:item_0:"))
        assert "Причина: Заболел" in latest_output(app)["text"]
        recent.assert_not_called()
        calendar_read.assert_not_called()
        card_ui.card_load.assert_not_awaited()
        assert c.UD_ADMIN_CLIENT_CARD not in app.app.user_data[ADMIN]
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["delete", "rename"])
async def test_history_rejects_changed_or_deleted_profile_before_history_read(card_ui, mocker, change):
    async with card_ui.application() as app:
        await open_card(app)
        recent = mocker.spy(appointment_history, "recent")
        calendar_read = mocker.spy(calendar, "get_raw_user_appointments")
        with card_ui.db.get_session() as session:
            client = session.get(Client, 3006)
            if change == "delete":
                session.delete(client)
            else:
                client.name = "Обновлённое имя"
            session.commit()

        await app.send(data=button(app, "admin_card:history:"))

        expected = "Клиент удалён" if change == "delete" else "Данные клиента изменились"
        assert expected in latest_output(app)["text"]
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["phase"] == "error"
        recent.assert_not_called()
        calendar_read.assert_not_called()
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
async def test_return_from_history_reloads_card_without_an_extra_refresh_button(card_ui):
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:history:"))
        with card_ui.db.get_session() as session:
            session.get(Client, 3006).name = "Обновлённое имя"
            session.commit()
        card_ui.card_load.reset_mock()
        await app.send(data=button(app, "meeting_history:exit:"))
        card_ui.card_load.assert_awaited_once()
        assert "Обновлённое имя" in latest_output(app)["text"]
        assert not any(value.startswith("admin_card:card:") for value in callbacks(app))
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_only_uses_selected_client_original_etag_and_one_confirmation(card_ui):
    async with card_ui.application() as app:
        confirm = await cancel_preview(app)
        app.cancel.assert_not_awaited()
        await app.send(data=confirm)
        app.cancel.assert_awaited_once()
        admin, client_id, client, source = app.cancel.await_args.args
        assert (admin, client_id) == (ADMIN, 3006)
        assert client["name"] == "Алексей Волков"
        assert all(source[key] == card_ui.source[key] for key in ("id", "etag", "start", "end", "extendedProperties"))
        assert "Регулярное расписание сохранено" in latest_output(app)["text"]
        await app.send(data=confirm)
        app.cancel.assert_awaited_once()
        with card_ui.db.get_session() as session:
            assert session.query(RecurringBooking).filter_by(chat_id=3006).one()


@pytest.mark.asyncio
async def test_move_preview_preserves_source_and_only_confirms_the_selected_destination(card_ui):
    async with card_ui.application() as app:
        confirm = await move_preview(app)
        app.move.assert_not_awaited()
        assert not card_ui.calendar.writes
        assert "Старая встреча сохраняется" in latest_output(app)["text"]
        rows = latest_output(app)["reply_markup"]["inline_keyboard"]
        assert [[item["text"] for item in row] for row in rows] == [
            ["Да, перенести"], ["✏️ Изменить выбор"], ["Не менять запись"],
        ]
        await app.send(data=confirm)
        app.move.assert_awaited_once()
        admin, client_id, client, source, slot = app.move.await_args.args
        assert (admin, client_id) == (ADMIN, 3006)
        assert client["chat_id"] == 3006
        assert all(source[key] == card_ui.source[key] for key in ("id", "etag", "start", "end", "extendedProperties"))
        assert slot["event_id"] == card_ui.destination["id"]
        assert slot["etag"] == card_ui.destination["etag"]
        await app.send(data=confirm)
        app.move.assert_awaited_once()


@pytest.mark.asyncio
async def test_move_time_picker_reads_only_selected_day_and_reopening_is_fresh(card_ui, mocker):
    reads = mocker.spy(calendar, "get_free_slots_for_date_range")
    async with card_ui.application() as app:
        await move_preview(app)
        assert reads.await_count == 2
        first, last = reads.await_args_list[0].args
        assert (last - first).days == client_card.MAX_MANUAL_BOOKING_DAYS_AHEAD - 1
        day = dt.datetime.fromisoformat(card_ui.destination["start"]["dateTime"]).date()
        assert reads.await_args_list[1].args == (day, day)

        card_ui.calendar.events[card_ui.destination["id"]]["summary"] = "Alter: Synthetic occupied"
        await app.send(data=button(app, "admin_card:times:"))
        assert reads.await_count == 3
        assert reads.await_args.args == (day, day)
        assert "Подходящих слотов больше нет" in latest_output(app)["text"]
        assert not any(value.startswith("admin_card:pick_") for value in callbacks(app))

        await app.send(data=button(app, "admin_card:dates:"))
        assert reads.await_count == 4
        assert reads.await_args.args == (first, last)
        app.move.assert_not_awaited()
        assert not card_ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["cancel", "move"])
async def test_returning_to_card_invalidates_old_confirmation(card_ui, operation):
    async with card_ui.application() as app:
        confirm = await (cancel_preview(app) if operation == "cancel" else move_preview(app))
        await app.send(data=button(app, "admin_card:card:"))
        await app.send(data=confirm)
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["menu", "expired", "other-admin", "non-admin", "wrong-chat", "blocked", "renamed"])
async def test_invalid_confirmations_never_mutate_the_selected_clients_appointments(card_ui, interruption):
    async with card_ui.application() as app:
        confirm = await cancel_preview(app)
        kwargs = {}
        if interruption == "menu":
            await app.send(panel.MAIN)
            assert c.UD_ADMIN_CLIENT_CARD not in app.app.user_data[ADMIN]
        elif interruption == "expired":
            app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["expires"] = 0
        elif interruption in {"other-admin", "non-admin"}:
            kwargs["user_id"] = OTHER_ADMIN if interruption == "other-admin" else 99999
        elif interruption == "wrong-chat":
            kwargs["chat_id"] = 33333
        else:
            with card_ui.db.get_session() as session:
                if interruption == "blocked":
                    session.add(BlockedUser(chat_id=3006, blocked_by=ADMIN))
                else:
                    session.get(Client, 3006).name = "Changed synthetic profile"
                session.commit()
        await app.send(data=confirm, **kwargs)
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
async def test_blocked_client_card_forbids_booking_changes_and_remains_contactable(card_ui):
    with card_ui.db.get_session() as session:
        session.add(BlockedUser(chat_id=3006, blocked_by=ADMIN))
        session.commit()
    async with card_ui.application() as app:
        await open_card(app)
        assert "запись и перенос недоступны" in latest_output(app)["text"]
        assert not any(value.split(":")[1] in {"book", "cancel", "move", "message"} for value in callbacks(app))
        assert any(item.get("url") == "https://t.me/synthetic_5" for row in latest_output(app)["reply_markup"]["inline_keyboard"] for item in row)


@pytest.mark.asyncio
async def test_booking_from_card_returns_to_the_same_card_and_query(card_ui):
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:book:"))
        assert app.state() is State.ADMIN_BOOKING
        assert app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]["return_card"] is True
        await app.send(data=button(app, "admin_book:list:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["client"]["chat_id"] == 3006
        await app.send(data=button(app, "admin_card:list:"))
        assert visible_ids(app) == {3006, 3007}


@pytest.mark.asyncio
async def test_missing_notification_does_not_invalidate_success_or_retry_cancel(card_ui):
    async with card_ui.application() as app:
        confirm = await cancel_preview(app)
        app.cancel.return_value["client_notification_key"] = None
        await app.send(data=confirm)
        text = latest_output(app)["text"]
        assert "✅ Встреча отменена" in text and "Сообщите клиенту самостоятельно" in text
        await app.send(data=confirm)
        app.cancel.assert_awaited_once()


@pytest.mark.asyncio
async def test_calendar_outage_is_not_reported_as_no_appointments(card_ui, monkeypatch):
    read_appointments = calendar.get_raw_user_appointments
    monkeypatch.setattr(calendar, "get_raw_user_appointments", AsyncMock(side_effect=calendar.CalendarServiceError("offline")))
    async with card_ui.application() as app:
        await open_card(app)
        assert "Календарь временно недоступен" in latest_output(app)["text"]
        assert "Будущих встреч через бота нет" not in latest_output(app)["text"]
        assert not any(value.split(":")[1] in {"move", "cancel"} for value in callbacks(app))
        rows = latest_output(app)["reply_markup"]["inline_keyboard"]
        assert any(item["text"] == "🔄 Повторить загрузку" for row in rows for item in row)
        monkeypatch.setattr(calendar, "get_raw_user_appointments", read_appointments)
        await app.send(data=button(app, "admin_card:card:"))
        assert not any(value.startswith("admin_card:card:") for value in callbacks(app))
        assert any(value.startswith("admin_card:move:") for value in callbacks(app))


@pytest.mark.asyncio
async def test_opening_card_after_uncertain_write_only_reads_and_never_repeats_transfer(card_ui):
    async with card_ui.application() as app:
        confirmation = await move_preview(app)
        app.move.side_effect = calendar.CalendarWriteUncertainError("synthetic uncertainty")
        await app.send(data=confirmation)
        assert "Не повторяйте действие" in latest_output(app)["text"]
        assert not any(value.startswith("admin_card:confirm_move:") for value in callbacks(app))
        card_ui.card_load.reset_mock()
        await app.send(data=button(app, "admin_card:card:"))
        card_ui.card_load.assert_awaited_once()
        app.move.assert_awaited_once()
        app.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_history_is_honest_and_contains_no_clinical_or_private_details(card_ui):
    card_ui.calendar.events.clear()
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:history:"))
        assert "Пока нет прошедших или отменённых встреч" in latest_output(app)["text"]
        assert "не подтверждает посещение" in latest_output(app)["text"]
        assert "PRIVATE_DESCRIPTION" not in str(app.request.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["expired", "wrong-client", "unicode", "other-admin"])
async def test_invalid_card_entry_cannot_load_an_unselected_client(card_ui, invalid):
    async with card_ui.application() as app:
        await search(app, "Алексей")
        entry = button(app, "admin_card:open:")
        parts, kwargs = entry.split(":"), {}
        if invalid == "expired":
            app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD_VIEW]["expires"] = 0
        elif invalid == "wrong-client":
            parts[3] = "3008"
        elif invalid == "unicode":
            parts[2] = "я" * 16
        else:
            kwargs["user_id"] = OTHER_ADMIN
        card_ui.card_load.reset_mock()
        await app.send(data=":".join(parts), **kwargs)
        card_ui.card_load.assert_not_awaited()
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()
