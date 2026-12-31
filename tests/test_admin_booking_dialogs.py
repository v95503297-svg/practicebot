"""Offline admin-booking routes; only the new scheduler boundary is substituted."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, TimedOut

from appointment_bot import config, google_calendar_services as calendar
from appointment_bot.database_models import BlockedUser, Client, NotificationOutbox
from appointment_bot.handlers import admin_panel_handlers as panel, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.notifications import NotificationService
from test_admin_client_search import ADMIN, OTHER_ADMIN, button, callbacks, latest_output, search, search_ui, visible_ids  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


def slot(event_id, start):
    return {"event_id": event_id, "etag": '"synthetic-version"', "time_str": start.strftime("%H:%M"),
            "start_obj": {"dateTime": start.isoformat()},
            "end_obj": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()}}


@pytest.fixture
def admin_booking_ui(search_ui, monkeypatch, mocker):
    now = dt.datetime.now(config.DEFAULT_TIMEZONE).replace(microsecond=0)
    soon = slot("synthetic-soon-" + "x" * 1024, now + dt.timedelta(hours=1))
    later = slot("synthetic-later", now + dt.timedelta(hours=15))
    all_slots = {}
    for value in (soon, later):
        date = value["start_obj"]["dateTime"].split("T")[0]
        all_slots.setdefault(date, []).append(value)
    notifications = NotificationService(search_ui.db)
    # No background delivery is run by this dialog harness. An admin's result
    # must not acknowledge the recipient's pending notification on their behalf.
    no_delivery = AsyncMock(return_value=0)
    monkeypatch.setattr(notifications, "deliver", no_delivery)
    acknowledge = mocker.spy(notifications, "acknowledge")
    controls = {"limit_reached": False, "slots_by_date": all_slots}

    def client_snapshot(client_id):
        with search_ui.db.get_session() as session:
            client = session.get(Client, client_id)
            return {key: getattr(client, key) for key in ("chat_id", "name", "telegram_contact", "reminder_hours")}

    async def options(admin_id, client_id, *, expected_client=None, selected_date=None):
        assert admin_id in {ADMIN, OTHER_ADMIN}
        client = client_snapshot(client_id)
        if expected_client is not None:
            assert expected_client == client
        result = {"client": client, "appointments": [], **deepcopy(controls)}
        if selected_date is not None:
            result["slots_by_date"] = {key: value for key, value in result["slots_by_date"].items()
                                       if key == selected_date.isoformat()}
        return result

    async def book(admin_id, client_id, expected_client, selected_slot):
        assert admin_id in {ADMIN, OTHER_ADMIN}
        client = client_snapshot(client_id)
        assert expected_client == client
        key = notifications.enqueue("booking_client:synthetic", client_id,
                                    "Synthetic pending client notification", subject_id=client_id)
        admin_key = notifications.enqueue("booking_admin:synthetic", ADMIN,
                                          "Synthetic pending admin notification", subject_id=client_id)
        return {"booked": True, "client": client, "slot": deepcopy(selected_slot),
                "client_notification_key": key, "admin_notification_key": admin_key}

    @asynccontextmanager
    async def application():
        async with search_ui.application() as app:
            app.options, app.book = AsyncMock(side_effect=options), AsyncMock(side_effect=book)
            monkeypatch.setattr(app.scheduler, "admin_booking_options", app.options)
            monkeypatch.setattr(app.scheduler, "admin_book_appointment", app.book)
            app.app.bot_data["notifications"] = notifications
            yield app

    return SimpleNamespace(application=application, db=search_ui.db, calendar=search_ui.calendar,
                           soon=soon, later=later, now=now, controls=controls,
                           acknowledge=acknowledge, no_delivery=no_delivery)


async def client_list(app):
    await search(app, "Алексей")
    await app.send(data=button(app, "admin_clients:search_page:", page=1))
    assert visible_ids(app) == {3006, 3007}


def legacy_pick(app, client_id=3006):
    """Exercise previously issued safe callbacks without adding them to the new menu."""
    view = app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING_VIEW]
    return f"admin_book:pick:{view['token']}:{client_id}"


async def pick_client(app, client_id=3006):
    await client_list(app)
    choices = [value for value in callbacks(app) if value.startswith("admin_card:open:") and value.endswith(":" + str(client_id))]
    assert len(choices) == 1
    await app.send(data=choices[0])
    assert app.state() is State.ADMIN_CLIENT_CARD
    booking = button(app, "admin_card:book:")
    await app.send(data=booking)
    assert app.state() is State.ADMIN_BOOKING
    return booking


async def preview(app):
    await pick_client(app)
    day = button(app, "admin_book:pick_0:")
    await app.send(data=day)
    choice = button(app, "admin_book:pick_0:")
    await app.send(data=choice)
    assert app.state() is State.ADMIN_BOOKING
    return button(app, "admin_book:confirm:")


@pytest.mark.asyncio
async def test_regular_from_card_backtracking_and_single_confirmation_use_selected_client(search_ui, mocker):
    from appointment_bot.meeting_history import ensure_profile
    from appointment_bot.database_models import RecurringBooking
    from appointment_bot.recurrence import FREQUENCIES

    refresh = mocker.patch("appointment_bot.handlers.subscription_handlers._schedule_recurring_refresh",
                           side_effect=RuntimeError("queue unavailable"))
    with search_ui.db.get_session() as session, session.begin():
        ensure_profile(session, 3006)
    search_ui.calendar.add_slot("first", days=2, hour=12)
    search_ui.calendar.add_slot("second", days=4, hour=16)
    async with search_ui.application() as app:
        async def click(action):
            await app.send(data=button(app, "admin_book:" + action + ":"))
        await client_list(app)
        await app.send(data=next(key for key in callbacks(app) if key.startswith("admin_card:open:") and key.endswith(":3006")))
        await app.send(data=button(app, "admin_card:regular:"))
        assert [row[0]["text"] for row in latest_output(app)["reply_markup"]["inline_keyboard"]][:-1] == list(FREQUENCIES.values())
        await click("pick_1")  # Twice a week.
        await click("pick_0")
        await click("pick_0")
        assert "второй день" in latest_output(app)["text"]
        await click("first")
        for _ in range(4):
            await click("pick_0")
        assert "16:00" in latest_output(app)["text"] and "Алексей Волков" in latest_output(app)["text"]
        confirm = button(app, "admin_book:confirm:")
        await app.send(data=confirm, user_id=3007)
        await app.send(data=confirm, chat_id=-100, chat_type="group")
        assert not search_ui.calendar.writes
        await app.send(data=confirm)
        assert "Регулярная запись сохранена" in latest_output(app)["text"]
        assert refresh.call_count == 1 and refresh.call_args.args[1] == 3006
        await app.send(data=confirm)
        with search_ui.db.get_session() as session:
            rule = session.query(RecurringBooking).one()
            assert (rule.chat_id, rule.time, rule.second_time) == (3006, "12:00", "16:00")
        assert len(search_ui.calendar.writes) == 1
        await click("list")
        assert app.state() is State.ADMIN_CLIENT_CARD
        await app.send(data=button(app, "admin_card:list:"))
        assert visible_ids(app) == {3006, 3007}


def assert_cleared(app):
    assert c.UD_ADMIN_BOOKING not in app.app.user_data[ADMIN]
    assert c.UD_ADMIN_BOOKING_VIEW not in app.app.user_data[ADMIN]


@pytest.mark.asyncio
async def test_date_picker_has_no_refresh_and_reopens_from_time_with_fresh_availability(admin_booking_ui):
    async with admin_booking_ui.application() as app:
        await pick_client(app)
        assert "selected_date" not in app.options.await_args.kwargs
        assert not any(value.startswith("admin_book:dates:") for value in callbacks(app))
        await app.send(data=button(app, "admin_book:pick_0:"))
        assert app.options.await_args.kwargs["selected_date"] == dt.date.fromisoformat(
            app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]["date"])
        app.options.reset_mock()
        admin_booking_ui.controls["slots_by_date"] = {}
        await app.send(data=button(app, "admin_book:dates:"))
        app.options.assert_awaited_once()
        assert "selected_date" not in app.options.await_args.kwargs
        assert "Подходящих свободных дат сейчас нет" in latest_output(app)["text"]
        assert not any(value.startswith(("admin_book:pick_", "admin_book:dates:")) for value in callbacks(app))
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_prioritized_time_pages_do_not_promise_chronological_navigation(admin_booking_ui):
    ui = admin_booking_ui
    tomorrow = ui.now + dt.timedelta(days=1)
    slots = [slot(f"option-{hour}", tomorrow.replace(hour=hour, minute=0)) for hour in range(7, 20)]
    slots[-1]["recommended"] = True
    ui.controls["slots_by_date"] = {tomorrow.date().isoformat(): slots}
    async with ui.application() as app:
        await pick_client(app)
        await app.send(data=button(app, "admin_book:pick_0:"))
        rows = latest_output(app)["reply_markup"]["inline_keyboard"]
        assert "⭐ Время рядом с другими встречами" in latest_output(app)["text"]
        assert "Удобнее терапевту" not in latest_output(app)["text"]
        assert [b["text"] for b in rows[0]] == ["⭐ 19:00"]
        assert [b["text"] for b in rows[1]] == ["07:00", "08:00", "09:00"]
        assert any(b["text"] == "Следующие ➡️" for row in rows for b in row)
        await app.send(data=button(app, "admin_book:page_1:"))
        rows = latest_output(app)["reply_markup"]["inline_keyboard"]
        assert any(b["text"] == "⬅️ Предыдущие" for row in rows for b in row)
        assert not any(b["text"] in ("⬅️ Раньше", "Позже ➡️") for row in rows for b in row)
        await app.send(data=button(app, "admin_book:pick_12:"))
        await app.send(data=button(app, "admin_book:times:"))
        assert button(app, "admin_book:pick_12:")
        app.book.assert_not_awaited()
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_booking_confirmation_has_only_confirm_change_and_cancel(admin_booking_ui):
    async with admin_booking_ui.application() as app:
        confirm = await preview(app)
        rows = latest_output(app)["reply_markup"]["inline_keyboard"]
        assert [[item["text"] for item in row] for row in rows] == [
            ["✅ Записать клиента"], ["✏️ Изменить выбор"], ["Не записывать"],
        ]
        await app.send(data=button(app, "admin_book:list:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
        await app.send(data=confirm)
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_selected_client_and_near_term_slot_reach_backend_only_after_confirmation(admin_booking_ui):
    ui = admin_booking_ui
    async with ui.application() as app:
        confirmation = await preview(app)
        assert dt.datetime.fromisoformat(ui.soon["start_obj"]["dateTime"]) - ui.now < dt.timedelta(hours=14)
        assert ui.soon["time_str"] in latest_output(app)["text"]
        assert "Алексей Волков" in latest_output(app)["text"]
        app.book.assert_not_awaited()
        assert not ui.calendar.writes
        assert all(len(value.encode()) <= 64 for value in callbacks(app))
        assert all(ui.soon["event_id"] not in value for value in callbacks(app))

        await app.send(data=confirmation)
        app.book.assert_awaited_once()
        args = app.book.await_args
        values = dict(zip(("admin_id", "client_id", "expected_client", "slot"), args.args)) | args.kwargs
        assert values["admin_id"] == ADMIN and values["client_id"] == 3006
        assert values["expected_client"]["name"] == "Алексей Волков"
        assert values["slot"]["event_id"] == ui.soon["event_id"]
        await app.send(data=confirmation)
        app.book.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_confirmation_does_not_acknowledge_an_undelivered_client_notification(admin_booking_ui):
    ui = admin_booking_ui
    async with ui.application() as app:
        await app.send(data=await preview(app))
        app.book.assert_awaited_once()
        with ui.db.get_session() as session:
            row = session.get(NotificationOutbox, "booking_client:synthetic")
            assert row.recipient_id == 3006 and row.status == "pending"
        assert all(call.args[0] != "booking_client:synthetic" for call in ui.acknowledge.call_args_list)


@pytest.mark.asyncio
async def test_back_navigation_preserves_original_search_and_page_without_booking(admin_booking_ui):
    async with admin_booking_ui.application() as app:
        await pick_client(app)
        await app.send(data=button(app, "admin_book:pick_0:"))
        old_slot = button(app, "admin_book:pick_0:")
        await app.send(data=button(app, "admin_book:dates:"))
        assert app.state() is State.ADMIN_BOOKING
        await app.send(data=button(app, "admin_book:list:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert "Алексей Волков" in latest_output(app)["text"]
        await app.send(data=button(app, "admin_card:list:"))
        assert app.state() is State.ADMIN_PANEL
        assert visible_ids(app) == {3006, 3007}
        search_state = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]
        assert search_state["query"] == "Алексей" and search_state["page"] == 1
        app.book.assert_not_awaited()
        await app.send(data=old_slot)
        app.book.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["main-menu", "other-section", "restart", "other-admin"])
async def test_confirmation_is_invalid_after_exit_restart_or_in_another_admins_chat(admin_booking_ui, interruption):
    ui = admin_booking_ui
    async with ui.application() as app:
        confirmation = await preview(app)
        if interruption == "main-menu":
            await app.send(panel.MAIN)
            assert_cleared(app)
        elif interruption == "other-section":
            await app.send(panel.SCHEDULE)
            assert_cleared(app)
        if interruption != "restart":
            app.options.reset_mock()
            await app.send(data=confirmation, user_id=OTHER_ADMIN if interruption == "other-admin" else ADMIN)
            app.book.assert_not_awaited()
            app.options.assert_not_awaited()
    if interruption == "restart":
        async with ui.application() as app:
            await app.send(data=confirmation)
            app.book.assert_not_awaited()
            app.options.assert_not_awaited()
    assert not ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [
    {"user_id": 99999}, {"chat_type": "group", "chat_id": -100}, {"chat_id": 22222},
])
async def test_private_admin_access_is_rechecked_at_pick_and_confirmation(admin_booking_ui, access):
    async with admin_booking_ui.application() as app:
        await client_list(app)
        pick = legacy_pick(app)
        await app.send(data=pick, **access)
        app.options.assert_not_awaited()
        app.book.assert_not_awaited()
        confirmation = await preview(app)
        app.options.reset_mock()
        await app.send(data=confirmation, **access)
        app.options.assert_not_awaited()
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_valid_page_token_cannot_pick_a_client_outside_the_visible_filtered_page(admin_booking_ui):
    async with admin_booking_ui.application() as app:
        await client_list(app)
        pick = legacy_pick(app)
        forged = pick.rsplit(":", 1)[0] + ":3008"
        await app.send(data=forged)
        app.options.assert_not_awaited()
        app.book.assert_not_awaited()
        assert "Мария Иванова" not in latest_output(app).get("text", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("obsolete", ["pick", "day", "slot"])
async def test_every_step_rotates_the_callback_token(admin_booking_ui, obsolete):
    async with admin_booking_ui.application() as app:
        pick = await pick_client(app)
        day = button(app, "admin_book:pick_0:")
        await app.send(data=day)
        selected = button(app, "admin_book:pick_0:")
        await app.send(data=selected)
        await app.send(data={"pick": pick, "day": day, "slot": selected}[obsolete])
        app.book.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["limit", "no-slots"])
async def test_limit_or_empty_availability_never_offers_a_confirmation(admin_booking_ui, unavailable):
    ui = admin_booking_ui
    if unavailable == "limit":
        ui.controls["limit_reached"] = True
    else:
        ui.controls["slots_by_date"] = {}
    async with ui.application() as app:
        await pick_client(app)
        assert not any(value.startswith(("admin_book:pick_", "admin_book:confirm:")) for value in callbacks(app))
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_result_delivery_failure_does_not_repeat_the_booking(admin_booking_ui, monkeypatch):
    async with admin_booking_ui.application() as app:
        confirmation = await preview(app)
        original = app.request.do_request
        fail_once = [True]

        async def fail_edit(url, method, request_data=None, **kwargs):
            if fail_once[0] and url.endswith("/editMessageText"):
                fail_once[0] = False
                raise BadRequest("Synthetic message edit failure")
            return await original(url, method, request_data, **kwargs)

        monkeypatch.setattr(app.request, "do_request", fail_edit)
        await app.send(data=confirmation)
        await app.send(data=confirmation)
        app.book.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [BadRequest, TimedOut])
async def test_callback_failure_does_not_drop_or_repeat_admin_booking(admin_booking_ui, monkeypatch, error_type):
    async with admin_booking_ui.application() as app:
        confirmation = await preview(app)
        original = app.request.do_request
        fail_once = [True]

        async def fail_answer(url, method, request_data=None, **kwargs):
            if fail_once[0] and url.endswith("/answerCallbackQuery"):
                fail_once[0] = False
                assert "token" not in app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]
                raise error_type("Synthetic callback answer failure")
            return await original(url, method, request_data, **kwargs)

        monkeypatch.setattr(app.request, "do_request", fail_answer)
        await app.send(data=confirmation)
        app.book.assert_awaited_once()
        assert "✅ Клиент записан" in latest_output(app)["text"]
        await app.send(data=confirmation)
        app.book.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_confirmation_does_not_suppress_task_cancellation(admin_booking_ui, monkeypatch):
    async with admin_booking_ui.application() as app:
        confirmation = await preview(app)
        original = app.request.do_request

        async def cancel_answer(url, method, request_data=None, **kwargs):
            if url.endswith("/answerCallbackQuery"):
                raise asyncio.CancelledError()
            return await original(url, method, request_data, **kwargs)

        monkeypatch.setattr(app.request, "do_request", cancel_answer)
        with pytest.raises(asyncio.CancelledError):
            await app.send(data=confirmation)
        assert "token" not in app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]
        app.book.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [calendar.CalendarConflictError("Synthetic conflict"),
                                   calendar.CalendarWriteUncertainError("Synthetic unknown outcome")])
async def test_calendar_failure_invalidates_confirmation_instead_of_retrying_booking(admin_booking_ui, error):
    async with admin_booking_ui.application() as app:
        confirmation = await preview(app)
        app.book.side_effect = error
        await app.send(data=confirmation)
        app.book.assert_awaited_once()
        assert not any(value.startswith("admin_book:confirm:") for value in callbacks(app))
        await app.send(data=confirmation)
        app.book.assert_awaited_once()


@pytest.mark.asyncio
async def test_date_selection_shows_the_clients_already_existing_appointment(admin_booking_ui):
    ui = admin_booking_ui
    existing = slot("existing", ui.now + dt.timedelta(days=2))
    ui.controls["appointments"] = [{"id": "existing", "start": existing["start_obj"], "end": existing["end_obj"]}]
    async with ui.application() as app:
        await pick_client(app)
        assert "Уже записан" in latest_output(app)["text"]
        assert existing["time_str"] in latest_output(app)["text"]
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_blocked_client_has_a_card_but_no_booking_action(admin_booking_ui):
    ui = admin_booking_ui
    with ui.db.get_session() as session:
        session.add(BlockedUser(chat_id=3006, blocked_by=ADMIN))
        session.commit()
    async with ui.application() as app:
        await client_list(app)
        assert not any(value.startswith("admin_book:pick:") for value in callbacks(app))
        entry = next(value for value in callbacks(app) if value.startswith("admin_card:open:") and value.endswith(":3006"))
        await app.send(data=entry)
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert not any(value.startswith("admin_card:book:") for value in callbacks(app))
        app.options.assert_not_awaited()
        app.book.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["view", "confirm"])
@pytest.mark.parametrize("invalid", ["expired", "я" * 16, "g" * 16])
async def test_expired_or_malformed_tokens_never_reach_the_scheduler(admin_booking_ui, stage, invalid):
    async with admin_booking_ui.application() as app:
        if stage == "view":
            await client_list(app)
            callback = legacy_pick(app)
            state = app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING_VIEW]
        else:
            callback = await preview(app)
            state = app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]
        if invalid == "expired":
            state["expires"] = 0
        else:
            parts = callback.split(":")
            parts[2] = invalid
            callback = ":".join(parts)
        app.options.reset_mock()
        await app.send(data=callback)
        app.options.assert_not_awaited()
        app.book.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("to_date", [False, True])
async def test_back_from_preview_invalidates_the_previous_confirmation(admin_booking_ui, to_date):
    async with admin_booking_ui.application() as app:
        confirmation = await preview(app)
        assert not any(value.startswith("admin_book:dates:") for value in callbacks(app))
        await app.send(data=button(app, "admin_book:times:"))
        assert app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]["stage"] == "time"
        if to_date:
            await app.send(data=button(app, "admin_book:dates:"))
            assert app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]["stage"] == "date"
        app.options.reset_mock()
        await app.send(data=confirmation)
        app.options.assert_not_awaited()
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_notification_is_reported_without_retrying_a_successful_booking(admin_booking_ui):
    async with admin_booking_ui.application() as app:
        confirmation = await preview(app)
        draft = app.app.user_data[ADMIN][c.UD_ADMIN_BOOKING]
        app.book.side_effect = None
        app.book.return_value = {"booked": True, "client": deepcopy(draft["client"]),
                                 "slot": deepcopy(draft["slot"]),
                                 "client_notification_key": None, "admin_notification_key": None}
        await app.send(data=confirmation)
        text = latest_output(app)["text"]
        assert "✅ Клиент записан" in text
        assert "Не удалось поставить уведомление в очередь" in text
        assert "Сообщите клиенту о встрече самостоятельно" in text
        assert not any(value.startswith("admin_book:confirm:") for value in callbacks(app))
        await app.send(data=confirmation)
        app.book.assert_awaited_once()


@pytest.mark.asyncio
async def test_legacy_pick_keeps_its_validation_and_returns_to_original_list(admin_booking_ui):
    async with admin_booking_ui.application() as app:
        await client_list(app)
        pick = legacy_pick(app)
        await app.send(data=pick)
        assert app.state() is State.ADMIN_BOOKING
        app.options.assert_awaited_once()
        await app.send(data=pick)
        app.options.assert_awaited_once()
        await app.send(data=button(app, "admin_book:list:"))
        assert app.state() is State.ADMIN_PANEL
        assert visible_ids(app) == {3006, 3007}
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Алексей"
        app.book.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_date_grid_restores_page_after_return_from_time(admin_booking_ui):
    ui = admin_booking_ui
    days = [(ui.now + dt.timedelta(days=i)).replace(hour=12, minute=0) for i in range(1, 11)]
    ui.controls["slots_by_date"] = {day.date().isoformat(): [slot(f"grid-{i}", day)]
                                    for i, day in enumerate(days)}
    async with ui.application() as app:
        await pick_client(app)
        assert len(latest_output(app)["reply_markup"]["inline_keyboard"][0]) == 2
        await app.send(data=button(app, "admin_book:page_1:"))
        await app.send(data=button(app, "admin_book:pick_9:"))
        await app.send(data=button(app, "admin_book:dates:"))
        assert button(app, "admin_book:pick_9:")
        assert "Страница 2 из 2" in latest_output(app)["text"]
        app.book.assert_not_awaited()
