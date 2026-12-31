"""Display zones never change Calendar slot identity or booking constraints."""

from copy import deepcopy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from appointment_bot import bot_keyboards, texts
from appointment_bot.appointment_cards import format_appointment_card, appointment_ics
from appointment_bot.client_admin import ClientAdminRepository
from appointment_bot.client_timezones import set_timezone
from appointment_bot.database_models import Client
from appointment_bot.handlers import booking_handlers, constants as c
from appointment_bot.handlers.states import State
from test_booking_confirmation import _scenario, booking_clock  # noqa: F401
from test_appointment_cards import cards, booked  # noqa: F401


@pytest.mark.parametrize("factory,prefix", [
    (bot_keyboards.create_time_inline_keyboard, "select_time"),
    (bot_keyboards.subscription_time_keyboard, "sub_time"),
])
@pytest.mark.parametrize("zone,expected", [
    ("Asia/Bangkok", "01.01.2031 · 02:00 Бангкок"),
    ("UTC+04:00", "23:00 UTC+04:00"),
    ("America/New_York", "14:00 America/New_York"),
])
def test_dual_zone_buttons_keep_recommendations_and_canonical_callback(factory, prefix, zone, expected):
    slots = [{"time_str": "23:00"}, {"time_str": "22:00", "recommended": True}]
    before = deepcopy(slots)
    keyboard = factory(slots, date_str="2030-12-31", client_timezone=zone)
    assert keyboard.inline_keyboard[0][0].text == f"⭐ 22:00 МСК · {expected}"
    assert keyboard.inline_keyboard[0][0].callback_data == f"{prefix}:22:00"
    assert keyboard.inline_keyboard[1][0].callback_data == f"{prefix}:23:00"
    assert len(keyboard.inline_keyboard[0]) == 1  # readable full-width times
    assert slots == before
    assert all(len(button.callback_data.encode()) <= 64 for row in keyboard.inline_keyboard for button in row)


@pytest.mark.parametrize("zone,label,local_date,local_range", [
    ("Asia/Bangkok", "Бангкок", "1 января 2031", "03:30 — 04:25"),
    ("UTC+04:00", "UTC+04:00", "1 января 2031", "00:30 — 01:25"),
    ("America/New_York", "America/New_York", "31 декабря 2030", "15:30 — 16:25"),
])
def test_card_displays_local_day_and_preserves_private_utc_calendar_export(zone, label, local_date, local_range):
    event = {"id": "synthetic", "start": {"dateTime": "2030-12-31T23:30:00+03:00"},
             "end": {"dateTime": "2031-01-01T00:25:00+03:00"}}
    original = deepcopy(event)
    before = appointment_ics(event, 101)
    card = format_appointment_card(event, zone)
    assert "31 декабря 2030" in card and local_date in card
    assert local_range in card and "23:30" in card
    assert f"Часовой пояс: {label}" in card
    assert "у вас" not in card.lower()
    assert event == original
    assert b"DTSTART:20301231T203000Z" in before
    assert b"DTSTART:20301231T203000Z" in appointment_ics(event, 101)
    assert "часы переводятся" not in card
    assert "(UTC" not in card


@pytest.mark.parametrize("zone,start,end,expected_range", [
    ("Europe/Berlin", "2026-10-25T00:30:00+00:00", "2026-10-25T01:25:00+00:00",
     "02:30 (UTC+02:00) — 02:25 (UTC+01:00)"),
    ("Europe/Berlin", "2026-03-29T00:30:00+00:00", "2026-03-29T01:25:00+00:00",
     "01:30 (UTC+01:00) — 03:25 (UTC+02:00)"),
    ("Australia/Lord_Howe", "2026-04-04T14:45:00+00:00", "2026-04-04T15:40:00+00:00",
     "01:45 (UTC+11:00) — 02:10 (UTC+10:30)"),
])
def test_card_explains_clock_changes_without_changing_appointment(zone, start, end, expected_range):
    event = {"id": "synthetic", "start": {"dateTime": start}, "end": {"dateTime": end}}
    original = deepcopy(event)
    card = format_appointment_card(event, zone)
    assert expected_range in card
    assert "Во время встречи часы переводятся. Длительность встречи не меняется." in card
    assert event == original
    assert dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start) == dt.timedelta(minutes=55)
    exported = appointment_ics(event, 101)
    for field, instant in (("DTSTART", start), ("DTEND", end)):
        utc_value = dt.datetime.fromisoformat(instant).strftime("%Y%m%dT%H%M%SZ")
        assert f"{field}:{utc_value}".encode() in exported


@pytest.mark.asyncio
async def test_booking_confirmation_and_success_show_zone_but_book_exact_original(booking_scenario, monkeypatch):
    update, context, service, slot = _scenario()
    with booking_scenario.db.get_session() as session:
        session.add(Client(chat_id=123, name="Synthetic", timezone_name="Asia/Bangkok"))
        session.commit()
    context.bot_data = {"db": booking_scenario.db}
    original = deepcopy(slot)
    monkeypatch.setattr(booking_handlers.gc_services, "get_free_slots", AsyncMock(return_value=[slot]))
    await booking_handlers.handle_time_callback(update, context)
    message = update.callback_query.edit_message_text.await_args.args[0]
    assert "12:00 МСК · 16:00 Бангкок" in message
    assert "у вас" not in message.lower()
    assert context.user_data[c.UD_BOOKING_SLOT] == original
    token = context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]
    update.callback_query.data = f"booking_confirm:{token}"
    state = await booking_handlers.handle_booking_confirmation(update, context, booking_service=service)
    assert state is State.CHOOSING
    service.book_appointment.assert_awaited_once_with(123, "Анна", "https://t.me/anna_test", original)
    assert any("12:00 МСК · 16:00 Бангкок" in call.args[0]
               for call in update.callback_query.edit_message_text.await_args_list)


@pytest.mark.asyncio
async def test_date_picker_and_back_read_current_timezone_not_cached(booking_scenario, monkeypatch):
    update, context, service, slot = _scenario()
    with booking_scenario.db.get_session() as session:
        session.add(Client(chat_id=123, name="Synthetic", timezone_name="Asia/Bangkok"))
        session.commit()
    context.bot_data = {"db": booking_scenario.db}
    context.user_data[c.UD_AVAILABLE_DATES] = ["2030-01-10"]
    update.callback_query.data = "select_date:2030-01-10"
    monkeypatch.setattr(booking_handlers.gc_services, "get_free_slots", AsyncMock(return_value=[slot]))
    assert await booking_handlers.handle_date_callback(update, context) is State.TIME
    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert "16:00 Бангкок" in keyboard.inline_keyboard[0][0].text
    set_timezone(booking_scenario.db, 123, "UTC-5")
    assert await booking_handlers._return_to_booking_times(update.callback_query, context) is State.TIME
    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert "04:00 UTC-05:00" in keyboard.inline_keyboard[0][0].text
    service.book_appointment.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_date_uses_moscow_date_and_local_time(booking_scenario, monkeypatch):
    update, context, _, slot = _scenario()
    with booking_scenario.db.get_session() as session:
        session.add(Client(chat_id=123, name="Synthetic", timezone_name="UTC-12:00"))
        session.commit()
    context.bot_data = {"db": booking_scenario.db}
    update.message = SimpleNamespace(text="10.01.2030", reply_text=AsyncMock())
    calendar = AsyncMock(return_value=[slot])
    monkeypatch.setattr(booking_handlers.gc_services, "get_free_slots", calendar)
    assert await booking_handlers.handle_manual_date_input(update, context) is State.TIME
    calendar.assert_awaited_once_with("2030-01-10")
    keyboard = update.message.reply_text.await_args.kwargs["reply_markup"]
    assert "09.01 · 21:00 UTC-12:00" in keyboard.inline_keyboard[0][0].text
    assert context.user_data[c.UD_SELECTED_DATE] == "2030-01-10"


@pytest.mark.asyncio
async def test_timezone_read_failure_does_not_issue_confirmation_or_book(monkeypatch):
    update, context, service, _ = _scenario()
    monkeypatch.setattr(booking_handlers, "read_context_timezone",
                        lambda *args: (_ for _ in ()).throw(SQLAlchemyError("synthetic")))
    assert await booking_handlers.handle_time_callback(update, context) is State.CHOOSING
    assert context.bot.send_message.await_args.kwargs["reply_markup"] == booking_handlers.keyboards.main_menu_keyboard(123)
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data
    assert "Не удалось" in update.callback_query.edit_message_text.await_args.args[0]
    service.book_appointment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["select_time", "confirm"])
async def test_corrupt_saved_timezone_fails_closed_before_calendar_write(booking_scenario, monkeypatch, stage):
    update, context, service, _ = _scenario()
    with booking_scenario.db.get_session() as session:
        session.add(Client(chat_id=123, name="Synthetic"))
        session.commit()
    context.bot_data = {"db": booking_scenario.db}
    calendar = AsyncMock()
    monkeypatch.setattr(booking_handlers.gc_services, "get_free_slots", calendar)
    if stage == "confirm":
        assert await booking_handlers.handle_time_callback(update, context) is State.CONFIRMING_BOOKING
        update.callback_query.data = f"booking_confirm:{context.user_data[c.UD_BOOKING_CONFIRM_TOKEN]}"
    with booking_scenario.db.get_session() as session:
        session.get(Client, 123).timezone_name = "UTC+99"
        session.commit()
    if stage == "confirm":
        assert await booking_handlers.handle_booking_confirmation(
            update, context, booking_service=service,
        ) is State.CHOOSING
    else:
        assert await booking_handlers.handle_time_callback(update, context) is State.CHOOSING
    assert "Не удалось прочитать часовой пояс" in update.callback_query.edit_message_text.await_args.args[0]
    assert context.bot.send_message.await_args.kwargs["reply_markup"] == booking_handlers.keyboards.main_menu_keyboard(123)
    assert c.UD_BOOKING_CONFIRM_TOKEN not in context.user_data
    service.book_appointment.assert_not_awaited()
    service.notify_admin_of_new_booking.assert_not_awaited()
    calendar.assert_not_awaited()


@pytest.mark.asyncio
async def test_timezone_change_invalidates_client_deletion_snapshot(booking_scenario):
    with booking_scenario.db.get_session() as session:
        before = ClientAdminRepository(session).snapshot(101)
    assert set_timezone(booking_scenario.db, 101, "Asia/Bangkok")
    with booking_scenario.db.get_session() as session:
        after = ClientAdminRepository(session).snapshot(101)
    assert after != before


@pytest.mark.asyncio
async def test_saved_card_reloads_timezone_after_restart_without_calendar_write(cards):
    event, reference = await booked(cards)
    before = deepcopy(cards.scenario.calendar.writes)
    set_timezone(cards.scenario.db, 101, "Asia/Bangkok")
    async with cards.application() as app:
        await app.send(f"appointment:open:{reference}")
        message = next(call["parameters"]["text"] for call in reversed(app.request.calls)
                       if call["method"] == "editMessageText")
        start = dt.datetime.fromisoformat(event["start"]["dateTime"])
        assert "Бангкок" in message
        assert (start + dt.timedelta(hours=4)).strftime("%H:%M") in message
        await app.send(app.button("appointment:list:"))
        latest = next(call["parameters"] for call in reversed(app.request.calls)
                      if call["method"] == "editMessageText")
        assert "Бангкок" in repr(latest["reply_markup"])
        assert "у вас" not in repr(latest["reply_markup"]).lower()
    assert cards.scenario.calendar.writes == before


@pytest.mark.asyncio
async def test_saved_card_with_corrupt_timezone_returns_safe_error_without_calendar_write(cards):
    _, reference = await booked(cards)
    before = deepcopy(cards.scenario.calendar.writes)
    with cards.scenario.db.get_session() as session:
        session.get(Client, 101).timezone_name = "UTC+99"
        session.commit()
    async with cards.application() as app:
        await app.send(f"appointment:open:{reference}")
        messages = [call["parameters"].get("text", "") for call in app.request.calls]
        assert any("Не удалось" in message for message in messages)
        assert not any("📅 Ваша встреча" in message or "UTC+99" in message for message in messages)
    assert cards.scenario.calendar.writes == before
