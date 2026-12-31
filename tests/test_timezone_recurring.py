"""Client timezone presentation never changes canonical recurring/move inputs."""

import datetime as dt
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from appointment_bot.client_timezones import format_booking_moment
from appointment_bot.handlers import constants as c
from appointment_bot.handlers import reschedule_handlers as move
from appointment_bot.handlers import subscription_handlers as regular
from appointment_bot.handlers.states import State
from appointment_bot.repositories import DatabaseOperationError
from appointment_bot.rescheduling import RescheduleResult


def context_and_update(user_data=None):
    query = SimpleNamespace(data="", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(reply_text=AsyncMock()))
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=123), message=None)
    context = SimpleNamespace(user_data=user_data or {}, bot_data={},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    return context, update


def slot(date="2030-01-10", time="23:30", event_id="target"):
    start = dt.datetime.fromisoformat(f"{date}T{time}:00+03:00")
    return {"event_id": event_id, "etag": '"v1"', "time_str": time,
            "start_obj": {"dateTime": start.isoformat()},
            "end_obj": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()}}


def event(selected_slot):
    return {"id": selected_slot["event_id"], "etag": selected_slot["etag"],
            "start": selected_slot["start_obj"], "end": selected_slot["end_obj"]}


def sent_text(update):
    return update.callback_query.edit_message_text.await_args.args[0]


def buttons(update):
    markup = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    return [button for row in markup.inline_keyboard for button in row]


@pytest.mark.asyncio
@pytest.mark.parametrize("zone,expected", [
    ("Asia/Tokyo", "23:30 МСК · 11.01 · 05:30 Asia/Tokyo"),
    ("Asia/Tbilisi", "23:30 МСК · 11.01 · 00:30 Тбилиси"),
    ("UTC+05:45", "23:30 МСК · 11.01 · 02:15 UTC+05:45"),
])
async def test_recurring_slots_show_next_local_day_but_keep_moscow_callback(monkeypatch, zone, expected):
    selected = slot()
    context, update = context_and_update({c.UD_SUBSCRIPTION_AVAILABLE_DATES: ["2030-01-10"]})
    monkeypatch.setattr(regular, "read_context_timezone", Mock(return_value=zone))
    monkeypatch.setattr(regular.gc_services, "get_free_slots", AsyncMock(return_value=[selected]))

    assert await regular._show_sub_times(update, context, "2030-01-10") is State.CHOOSING_SUB_TIME
    button = next(b for b in buttons(update) if b.callback_data == "sub_time:23:30")
    assert button.text == expected
    assert "Расписание закреплено по Москве" in sent_text(update)
    assert context.user_data[c.UD_SUBSCRIPTION_DATE] == "2030-01-10"
    assert context.user_data[c.UD_SUBSCRIPTION_SLOTS] == [selected]


@pytest.mark.asyncio
async def test_twice_weekly_preview_converts_each_date_across_dst_without_changing_rule(monkeypatch):
    first = {"date": "2027-03-26", "time": "12:00", "slot": slot("2027-03-26", "12:00", "first")}
    second = slot("2027-03-29", "12:00", "second")
    context, update = context_and_update({
        c.UD_SUBSCRIPTION_FIRST_SELECTION: deepcopy(first), c.UD_SUBSCRIPTION_FREQUENCY: "twice",
        c.UD_SUBSCRIPTION_DATE: "2027-03-29", c.UD_SUBSCRIPTION_SLOTS: [second],
    })
    update.callback_query.data = "sub_time:12:00"
    monkeypatch.setattr(regular, "read_context_timezone", Mock(return_value="Europe/Paris"))
    monkeypatch.setattr(regular, "_subscription_snapshot", Mock(return_value=()))

    assert await regular.handle_sub_time_selection(update, context, db=object()) is State.CONFIRMING_SUBSCRIPTION
    text = sent_text(update)
    assert format_booking_moment("2027-03-26", "12:00", "Europe/Paris") in text
    assert format_booking_moment("2027-03-29", "12:00", "Europe/Paris") in text
    assert "10:00 Europe/Paris" in text and "11:00 Europe/Paris" in text
    assert "у вас" not in text.lower()
    assert "Расписание по Москве" in text and "летнее/зимнее" in text
    preview = context.user_data[c.UD_SUBSCRIPTION_PREVIEW]
    rule = regular._schedule_from_preview(preview)
    assert rule["anchor_date"] == "2027-03-26"
    assert rule["time"] == rule["second_time"] == "12:00"
    assert preview["slot"] == first["slot"] and preview["second"]["slot"] == second


def test_second_recurring_date_prompt_is_explicit_about_moscow_dates():
    context, _ = context_and_update({c.UD_SUBSCRIPTION_FIRST_SELECTION: {
        "date": "2030-01-10", "time": "23:30",
    }})
    text = regular._sub_date_prompt(context, "Asia/Tokyo")
    assert format_booking_moment("2030-01-10", "23:30", "Asia/Tokyo") in text
    assert "вторую дату по Москве" in text and "повторяться каждую неделю" in text


@pytest.mark.asyncio
async def test_recurring_success_reports_first_dual_moment_without_mutating_preview(monkeypatch):
    selected = slot()
    preview = {"date": "2030-01-10", "time": "23:30", "frequency": "weekly", "slot": selected}
    before = deepcopy(preview)
    context, update = context_and_update({c.UD_NAME: "Synthetic"})
    notifications = object()
    context.bot_data["notifications"] = notifications
    replacement = SimpleNamespace(status="success", notification_key="synthetic-result")
    monkeypatch.setattr("appointment_bot.notifications.acknowledge_confirmation", Mock())

    assert await regular._report_sub_creation(
        update, context, object(), preview, replacement, selected, "Asia/Tokyo",
    ) is State.CHOOSING
    text = context.bot.send_message.await_args_list[0].args[1]
    assert format_booking_moment("2030-01-10", "23:30", "Asia/Tokyo") in text
    assert "Расписание закреплено по Москве" in text
    assert preview == before


@pytest.mark.asyncio
async def test_reschedule_slot_page_rereads_timezone_and_preserves_slot_snapshot(monkeypatch):
    selected = slot()
    source = event(slot("2030-01-09", "12:00", "source"))
    context, update = context_and_update({c.UD_RESCHEDULE: {"date": "2030-01-10", "source": source}})
    preference = Mock(side_effect=["Asia/Tokyo", "Europe/Paris"])
    monkeypatch.setattr(move, "read_context_timezone", preference)
    options = [("23:30", selected)]

    await move._render(update, context, "time", options)
    first = next(b for b in buttons(update) if b.callback_data.startswith("move:pick_0:"))
    assert first.text == "23:30 МСК · 11.01 · 05:30 Asia/Tokyo"
    assert context.user_data[c.UD_RESCHEDULE]["actions"]["pick_0"] == selected

    await move._render(update, context, "time", options)
    second = next(b for b in buttons(update) if b.callback_data.startswith("move:pick_0:"))
    assert second.text == "23:30 МСК · 21:30 Europe/Paris"
    assert preference.call_count == 2 and context.user_data[c.UD_RESCHEDULE]["date"] == "2030-01-10"


@pytest.mark.asyncio
async def test_reschedule_confirmation_shows_source_and_destination_at_their_own_offsets(monkeypatch):
    source = event(slot("2027-03-26", "12:00", "source"))
    target = slot("2027-03-29", "12:00")
    context, update = context_and_update({c.UD_RESCHEDULE: {"source": source, "slot": target}})
    monkeypatch.setattr(move, "read_context_timezone", Mock(return_value="Europe/Paris"))

    await move._render(update, context, "confirm", [])
    assert format_booking_moment("2027-03-26", "12:00", "Europe/Paris") in sent_text(update)
    assert format_booking_moment("2027-03-29", "12:00", "Europe/Paris") in sent_text(update)
    assert "10:00 Europe/Paris" in sent_text(update) and "11:00 Europe/Paris" in sent_text(update)
    assert "у вас" not in sent_text(update).lower()
    assert context.user_data[c.UD_RESCHEDULE]["slot"] == target


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "pending", "review", "unchanged"])
async def test_reschedule_only_success_reports_dual_destination(monkeypatch, status):
    source = event(slot("2030-01-09", "12:00", "source"))
    target = slot()
    context, update = context_and_update({c.UD_RESCHEDULE: {"source": source, "slot": target}})
    monkeypatch.setattr(move, "read_context_timezone", Mock(return_value="Asia/Tokyo"))
    result = RescheduleResult(status, "synthetic-old", "synthetic-new")
    service = AsyncMock(return_value=result)
    context.bot_data["scheduler_service"] = SimpleNamespace(reschedule_appointment=service)
    monkeypatch.setattr(move, "notify_reschedule", AsyncMock())
    monkeypatch.setattr(move.common_utils, "show_main_menu", AsyncMock(return_value=State.CHOOSING))
    await move._render(update, context, "confirm", [])
    update.callback_query.data = f"move:confirm:{context.user_data[c.UD_RESCHEDULE]['token']}"

    assert await move.handle_reschedule(update, context) is State.CHOOSING
    service.assert_awaited_once_with(123, source, target)
    if status == "success":
        assert format_booking_moment("2030-01-09", "12:00", "Asia/Tokyo") in sent_text(update)
        assert format_booking_moment("2030-01-10", "23:30", "Asia/Tokyo") in sent_text(update)
    else:
        assert sent_text(update) == result.message


@pytest.mark.asyncio
async def test_reschedule_preference_failure_prevents_calendar_mutation(monkeypatch):
    context, update = context_and_update({c.UD_RESCHEDULE: {
        "source": event(slot("2030-01-09", "12:00", "source")), "slot": slot(),
    }})
    preference = Mock(side_effect=["Asia/Tokyo", DatabaseOperationError("synthetic failure")])
    monkeypatch.setattr(move, "read_context_timezone", preference)
    service = AsyncMock()
    context.bot_data["scheduler_service"] = SimpleNamespace(reschedule_appointment=service)
    monkeypatch.setattr(move.common_utils, "show_main_menu", AsyncMock(return_value=State.CHOOSING))
    await move._render(update, context, "confirm", [])
    update.callback_query.data = f"move:confirm:{context.user_data[c.UD_RESCHEDULE]['token']}"

    assert await move.handle_reschedule(update, context) is State.CHOOSING
    service.assert_not_awaited()
