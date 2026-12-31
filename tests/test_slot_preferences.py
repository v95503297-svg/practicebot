"""Recommendation quality, unchanged availability, and both time pickers."""

import datetime
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import bot_keyboards as keyboards, google_calendar_services as calendar
from appointment_bot.booking_presentation import slot_choice_hint
from appointment_bot.handlers import booking_handlers, subscription_handlers, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.slot_preferences import recommend_nearby_slots


def slot(start, end, *, day="2030-01-01"):
    return {"time_str": start, "event_id": f"slot-{start}", "etag": '"v1"',
            "start_obj": {"dateTime": f"{day}T{start}:00+03:00"},
            "end_obj": {"dateTime": f"{day}T{end}:00+03:00"}}


def appointment(start_time="10:00", end_time="11:00", **changes):
    value = slot(start_time, end_time)
    return {"summary": "Клиент записан (Чужое имя)",
            "start": value["start_obj"], "end": value["end_obj"], **changes}


def options():
    return recommend_nearby_slots([
        slot("08:00", "09:00"), slot("09:00", "10:00"),
        slot("11:00", "12:00"), slot("15:00", "16:00"),
    ], [appointment()])


def test_adjacent_slots_on_both_sides_win_and_data_is_preserved():
    original = [slot("08:00", "09:00"), slot("09:00", "10:00"),
                slot("11:00", "12:00"), slot("15:00", "16:00")]
    snapshot = deepcopy(original)
    result = recommend_nearby_slots(original, [appointment()])
    assert [item["time_str"] for item in result if item["recommended"]] == ["09:00", "11:00"]
    assert [{key: value for key, value in item.items() if key != "recommended"} for item in result] == snapshot
    assert original == snapshot
    assert "Чужое имя" not in str(result)


@pytest.mark.parametrize("events", [
    [], [appointment(summary="Личная встреча")], [appointment(summary=None)],
    [appointment(summary=calendar.settings.FREE_SLOT_SUMMARY)],
    [appointment(status="cancelled")], [appointment(start={"date": "2030-01-01"})],
    [appointment(end={"dateTime": "некорректно"})],
    [appointment(start={"dateTime": "2030-01-02T10:00:00+03:00"},
                 end={"dateTime": "2030-01-02T11:00:00+03:00"})],
])
def test_no_artificial_preference_without_valid_client_appointments(events):
    result = recommend_nearby_slots([slot("09:00", "10:00"), slot("12:00", "13:00")], events)
    assert not any(item["recommended"] for item in result)
    assert "Все показанные варианты доступны" in slot_choice_hint(result)


def test_actual_duration_and_shortest_gap_matter_not_just_start_time():
    result = recommend_nearby_slots([
        slot("07:00", "08:00"), slot("08:30", "09:30"),
        slot("12:30", "13:30"), slot("13:00", "14:00"),
    ], [appointment("10:00", "12:00")])
    assert [item["time_str"] for item in result if item["recommended"]] == ["08:30", "12:30"]


@pytest.mark.parametrize("title", [
    "Alter: Тестовый клиент (client_test) (онлайн, индивидуально)",
    "📲 Alter: Тестовый клиент (client_test) (онлайн, индивидуально)",
    "🟦 Alter: Тестовый клиент (client_test) (онлайн, индивидуально)",
    "  📹️  Alter: Тестовый клиент (client_test) (онлайн, индивидуально)  ",
    "alter: Тестовый клиент (client_test) (очно, индивидуально)",
])
def test_alter_sessions_prioritize_neighboring_slots_without_exposing_identity(title):
    slots = [slot("09:00", "10:00"), slot("13:00", "14:00"), slot("15:00", "16:00")]
    result = recommend_nearby_slots(slots, [appointment("14:00", "15:00", summary=title)])
    assert [item["recommended"] for item in result] == [False, True, True]
    assert "Тестовый клиент" not in str(result)
    assert [item["event_id"] for item in result] == [item["event_id"] for item in slots]


@pytest.mark.parametrize("title", [
    calendar.settings.FREE_SLOT_SUMMARY, "Свободно - Alter (онлайн)",
    "Созвон с Alter: поддержка", "Отменено: Alter: Тестовый клиент",
    "Alteration: Тестовый клиент", "Alter:", "📲 Alter:   ", None, 42,
])
def test_mentions_of_alter_and_free_slots_are_not_client_sessions(title):
    result = recommend_nearby_slots([slot("13:00", "14:00")], [
        appointment("14:00", "15:00", summary=title),
    ])
    assert not result[0]["recommended"]


def test_cancelled_alter_session_does_not_influence_priority():
    result = recommend_nearby_slots([slot("13:00", "14:00")], [
        appointment("14:00", "15:00", summary="📲 Alter: Тестовый клиент", status="cancelled"),
    ])
    assert not result[0]["recommended"]


def test_bot_and_alter_sessions_are_ranked_together():
    result = recommend_nearby_slots([
        slot("09:00", "10:00"), slot("12:00", "13:00"), slot("15:00", "16:00"),
    ], [appointment(), appointment("14:00", "15:00", summary="📲 Alter: Тестовый клиент")])
    assert [item["recommended"] for item in result] == [True, False, True]


@pytest.mark.asyncio
async def test_alter_appointments_only_affect_recommendations_not_client_ownership(mocker):
    free = slot("13:00", "14:00")
    alter = appointment("14:00", "15:00", summary="📲 Alter: Тестовый клиент", id="alter-event")
    free_event = {"id": free["event_id"], "etag": free["etag"],
                  "summary": calendar.settings.FREE_SLOT_SUMMARY,
                  "start": free["start_obj"], "end": free["end_obj"]}
    mocker.patch.object(calendar, "_list_events", new_callable=AsyncMock, return_value=[alter, free_event])
    assert await calendar.get_free_slots("2030-01-01") == [{**free, "recommended": True}]
    assert await calendar.get_raw_user_appointments(123) == []
    assert await calendar.get_all_user_appointments(123) == []


def test_timezone_offsets_and_missing_offsets_use_configured_local_day():
    result = recommend_nearby_slots([slot("08:00", "09:00"), slot("10:00", "11:00")], [
        appointment(start={"dateTime": "2030-01-01T09:00:00+01:00"},
                    end={"dateTime": "2030-01-01T12:00:00"}),
    ])
    assert [item["recommended"] for item in result] == [False, True]


def test_overlapping_and_malformed_slots_are_not_recommended_but_not_removed():
    values = [slot("10:30", "11:30"), slot("12:00", "13:00"),
              slot("13:00", "12:00"), {"time_str": "14:00"}]
    result = recommend_nearby_slots(values, [appointment()])
    assert len(result) == len(values)
    assert [item["recommended"] for item in result] == [False, True, False, False]


@pytest.mark.parametrize("factory,prefix", [
    (keyboards.create_time_inline_keyboard, "select_time"),
    (keyboards.subscription_time_keyboard, "sub_time"),
])
def test_both_time_pickers_keep_every_time_and_existing_callbacks(factory, prefix):
    markup = factory(options())
    assert [[button.text for button in row] for row in markup.inline_keyboard[:2]] == [
        ["⭐ 09:00", "⭐ 11:00"], ["08:00", "15:00"],
    ]
    assert [button.callback_data for row in markup.inline_keyboard[:2] for button in row] == [
        f"{prefix}:09:00", f"{prefix}:11:00", f"{prefix}:08:00", f"{prefix}:15:00",
    ]
    assert "другое доступное время" in slot_choice_hint(options())
    assert "тоже можно свободно выбрать" in slot_choice_hint(options())
    assert len(slot_choice_hint(options())) <= 180


def test_all_recommended_times_do_not_claim_another_group_exists():
    values = [item for item in options() if item["recommended"]]
    assert "Удобнее терапевту" in slot_choice_hint(values)
    assert "По возможности" in slot_choice_hint(values)
    assert "другое доступное время" not in slot_choice_hint(values)


@pytest.mark.asyncio
async def test_calendar_recommendations_share_request_and_expose_only_slot_data(mocker):
    free = slot("09:00", "10:00")
    events = [{"id": free["event_id"], "etag": free["etag"],
               "summary": calendar.settings.FREE_SLOT_SUMMARY,
               "start": free["start_obj"], "end": free["end_obj"]}, appointment()]
    read = mocker.patch.object(calendar, "_list_events", new_callable=AsyncMock, return_value=events)
    result = await calendar.get_free_slots("2030-01-01")
    read.assert_awaited_once()
    params = read.await_args.args[0]
    assert "q" not in params
    assert "description" not in params["fields"]
    assert result == [{**free, "recommended": True}]
    assert "Чужое имя" not in str(result)
    read.reset_mock()
    await calendar.get_free_slots_for_date_range(datetime.date(2030, 1, 1), datetime.date(2030, 1, 2))
    assert read.await_args.args[0]["q"] == calendar.settings.FREE_SLOT_SUMMARY


def scenario():
    message = SimpleNamespace(chat=SimpleNamespace(id=123), reply_text=AsyncMock(), text="01.01.2030")
    query = SimpleNamespace(message=message, data="select_date:2030-01-01",
                            answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(callback_query=query, message=message, effective_chat=message.chat)
    context = SimpleNamespace(user_data={c.UD_NAME: "Анна", c.UD_AVAILABLE_DATES: ["2030-01-01"],
                                        c.UD_SELECTED_DATE: "2030-01-01"},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    return update, context


@pytest.mark.asyncio
@pytest.mark.parametrize("flow", ["date", "back", "subscription"])
async def test_choice_and_return_screens_explain_other_times_are_available(mocker, flow):
    update, context = scenario()
    mocker.patch.object(calendar, "get_free_slots", new_callable=AsyncMock, return_value=options())
    if flow == "date":
        state = await booking_handlers.handle_date_callback(update, context)
    elif flow == "back":
        state = await booking_handlers._return_to_booking_times(update.callback_query, context)
    else:
        state = await subscription_handlers._show_sub_times(update, context, "2030-01-01")
    assert state in (State.TIME, State.CHOOSING_SUB_TIME)
    call = update.callback_query.edit_message_text.await_args
    text = call.kwargs.get("text") or call.args[0]
    assert "другое доступное время" in text
    assert "тоже можно свободно выбрать" in text
    assert "Чужое имя" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("time", ["09:00", "15:00"])
async def test_both_preferred_and_other_times_enter_same_booking_confirmation(time):
    update, context = scenario()
    context.user_data[c.UD_SLOTS] = options()
    update.callback_query.data = f"select_time:{time}"
    assert await booking_handlers.handle_time_callback(update, context) == State.CONFIRMING_BOOKING
    selected = context.user_data[c.UD_BOOKING_SLOT]
    assert selected["time_str"] == time
    assert selected["event_id"] == f"slot-{time}"
    assert selected["etag"] == '"v1"'
