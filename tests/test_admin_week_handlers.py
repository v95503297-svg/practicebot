"""Private weekly navigation, stale callback safety and Telegram-sized pages."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import therapist_schedule as schedule
from appointment_bot.config import settings
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.handlers import admin_week_handlers as handlers, admin_panel_handlers as panel
from appointment_bot.handlers.constants import UD_ADMIN_SECTION
from appointment_bot.handlers.states import State
from test_admin_week_schedule import MONDAY, event


def update(*, user_id=1001, chat_id=None, private=True, data=None, message_id=50):
    message = SimpleNamespace(message_id=message_id, has_protected_content=True,
                              reply_text=AsyncMock(return_value=SimpleNamespace(message_id=50)))
    query = None if data is None else SimpleNamespace(data=data, message=message, answer=AsyncMock(),
                                                    edit_message_text=AsyncMock(), edit_message_reply_markup=AsyncMock())
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id),
                           effective_chat=SimpleNamespace(id=chat_id if chat_id is not None else user_id,
                                                          type="private" if private else "group"),
                           callback_query=query, message=message if query is None else None, effective_message=message)


@pytest.fixture
def weekly(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_IDS", [1001])
    monkeypatch.setattr(handlers, "_now", lambda: schedule.midnight(MONDAY) + dt.timedelta(hours=10))
    events = [event("Synthetic client"), event("Other", source="alter", day=1)]
    reader = AsyncMock(side_effect=lambda first, **kw: schedule.summarize_week(events, first))
    daily_reader = AsyncMock(side_effect=lambda day, **kw: schedule.summarize_week(
        events, schedule.monday_for(day),
    ).days[day.weekday()])
    monkeypatch.setattr(schedule, "load_week", reader)
    monkeypatch.setattr(schedule, "load_day", daily_reader)
    context = SimpleNamespace(user_data={}, bot_data={})
    return SimpleNamespace(context=context, events=events, reader=reader, daily_reader=daily_reader)


def callback(case, action):
    data = case.context.user_data[handlers.UD_ADMIN_WEEK]
    return f"admin_week:{action}:{data['token']}"


@pytest.mark.asyncio
async def test_day_text_and_buttons_share_one_sorted_timeline(weekly, mocker):
    timeline = mocker.spy(handlers, "_timeline")
    await handlers.show_day(update(), weekly.context, MONDAY)
    timeline.assert_called_once()
    weekly.daily_reader.assert_awaited_once_with(MONDAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"user_id": 2002}, {"private": False}, {"chat_id": 2002}])
@pytest.mark.parametrize("is_callback", [False, True])
async def test_only_an_admins_own_private_chat_can_read_calendar(weekly, identity, is_callback):
    message = update(**identity, data="admin_week:current:0000000000000000" if is_callback else None)
    result = await (handlers.week_callback(message, weekly.context) if is_callback else handlers.show_week(message, weekly.context))
    assert result is None
    weekly.reader.assert_not_awaited()
    assert not weekly.context.user_data


@pytest.mark.asyncio
async def test_week_navigation_rotates_tokens_and_fetches_fresh_calendar(weekly):
    first = update()
    assert await handlers.show_week(first, weekly.context) == State.ADMIN_PANEL
    initial_text = first.effective_message.reply_text.await_args.args[0]
    assert "Synthetic client" in initial_text and "[Alter]" in initial_text
    assert first.effective_message.reply_text.await_args.kwargs["protect_content"] is True
    assert first.effective_message.reply_text.await_args.kwargs["parse_mode"] is None
    original = callback(weekly, "next")
    next_screen = update(data=original)
    assert await handlers.week_callback(next_screen, weekly.context) == State.ADMIN_PANEL
    weekly.reader.assert_awaited_with(MONDAY + dt.timedelta(days=7))
    assert weekly.context.user_data[handlers.UD_ADMIN_WEEK]["week_start"] == "2030-01-14"
    assert "Synthetic client" not in next_screen.callback_query.edit_message_text.await_args.args[0]
    assert weekly.context.user_data[UD_ADMIN_SECTION] == "schedule"

    calls = weekly.reader.await_count
    await handlers.week_callback(update(data=original), weekly.context)
    assert weekly.reader.await_count == calls
    await handlers.week_callback(update(data=callback(weekly, "previous")), weekly.context)
    weekly.reader.assert_awaited_with(MONDAY)
    assert "current" not in weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"]
    await handlers.week_callback(update(data=callback(weekly, "next")), weekly.context)
    await handlers.week_callback(update(data=callback(weekly, "current")), weekly.context)
    weekly.reader.assert_awaited_with(MONDAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", ["expired", "missing", "bad-token", "wrong-message", "unknown-action"])
async def test_stale_or_forged_callback_cannot_read_or_replace_current_view(weekly, stale):
    await handlers.show_week(update(), weekly.context)
    data = callback(weekly, "next")
    message_id = 50
    if stale == "expired":
        weekly.context.user_data[handlers.UD_ADMIN_WEEK]["expires"] = 0
    elif stale == "missing":
        weekly.context.user_data.clear()
    elif stale == "bad-token":
        data = "admin_week:next:0000000000000000"
    elif stale == "wrong-message":
        message_id = 51
    else:
        data = callback(weekly, "day_99")
    weekly.reader.reset_mock()
    invalid = update(data=data, message_id=message_id)
    await handlers.week_callback(invalid, weekly.context)
    weekly.reader.assert_not_awaited()
    invalid.callback_query.answer.assert_awaited_once()
    invalid.callback_query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_large_day_has_paginated_full_timeline_and_long_unicode_names_stay_bounded(weekly):
    weekly.events[:] = [event(f"{index:03d}-" + "🙂" * 300, hour=8 + index / 20, duration=0.1) for index in range(80)]
    opened = update()
    await handlers.show_week(opened, weekly.context)
    text = opened.effective_message.reply_text.await_args.args[0]
    assert "ещё 78" in text
    assert len(text.encode("utf-16-le")) // 2 < 4096
    next_action, rendered, rendered_labels, seen = "day_0", [], [], []
    while next_action:
        message = update(data=callback(weekly, next_action))
        await handlers.week_callback(message, weekly.context)
        text = message.callback_query.edit_message_text.await_args.args[0]
        rendered.append(text)
        assert len(text.encode("utf-16-le")) // 2 < 4096
        keyboard = message.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        all_buttons = [button for row in keyboard.inline_keyboard for button in row]
        assert all(len(button.callback_data.encode("utf-8")) <= 64 for button in all_buttons)
        event_buttons = [button for button in all_buttons if button.callback_data.startswith("admin_week:event_")]
        rendered_labels.extend(button.text for button in event_buttons)
        data = weekly.context.user_data[handlers.UD_ADMIN_WEEK]
        seen.extend(data["actions"][button.callback_data.split(":")[1]] for button in event_buttons)
        assert all(len(button.text.encode("utf-16-le")) // 2 < 200 for button in event_buttons)
        assert all(f"{index:03d}-" not in text for index in range(80))
        forward = next((button for button in all_buttons if button.text == "Позже ➡️"), None)
        next_action = forward.callback_data.split(":")[1] if forward else None
    assert len(rendered) == 10
    assert weekly.reader.await_count == 1
    assert weekly.daily_reader.await_count == 10
    joined = "\n".join(rendered_labels)
    assert all(f"{index:03d}-" in joined for index in range(80))
    assert len(seen) == len(set(seen)) == 80
    assert set(seen) == {item["id"] for item in weekly.events}


@pytest.mark.asyncio
async def test_calendar_failure_is_not_empty_schedule_and_can_retry(weekly):
    weekly.reader.side_effect = CalendarServiceError("Do not expose synthetic private response")
    opened = update()
    assert await handlers.show_week(opened, weekly.context) == State.ADMIN_PANEL
    text = opened.effective_message.reply_text.await_args.args[0]
    assert "не означает" in text and "Synthetic" not in text and "private" not in text
    weekly.reader.side_effect = lambda first: schedule.summarize_week(weekly.events, first)
    retried = update(data=callback(weekly, "retry"))
    await handlers.week_callback(retried, weekly.context)
    assert "Synthetic client" in retried.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_return_restores_schedule_panel_and_discards_week_state(weekly):
    await handlers.show_week(update(), weekly.context)
    returning = update(data=callback(weekly, "back"))
    assert await handlers.week_callback(returning, weekly.context) == State.ADMIN_PANEL
    assert handlers.UD_ADMIN_WEEK not in weekly.context.user_data
    assert weekly.context.user_data[UD_ADMIN_SECTION] == "schedule"
    assert returning.effective_message.reply_text.await_args.kwargs["reply_markup"] == panel.panel_keyboard("schedule")


@pytest.mark.asyncio
async def test_day_only_offers_local_back_and_rejects_unissued_week_controls(weekly):
    await handlers.show_week(update(), weekly.context)
    await handlers.week_callback(update(data=callback(weekly, "day_0")), weekly.context)
    assert weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"] == {
        "event_0": weekly.events[0]["id"], "overview": None,
    }
    for action in ("next", "previous", "current", "back"):
        weekly.reader.reset_mock()
        invalid = update(data=callback(weekly, action))
        await handlers.week_callback(invalid, weekly.context)
        weekly.reader.assert_not_awaited()
        invalid.callback_query.edit_message_text.assert_not_awaited()
    await handlers.week_callback(update(data=callback(weekly, "overview")), weekly.context)
    assert "day_0" in weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"]
    assert "back" in weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"]


@pytest.mark.asyncio
async def test_failed_day_read_still_has_local_back_without_duplicate_navigation(weekly):
    await handlers.show_week(update(), weekly.context)
    weekly.daily_reader.side_effect = CalendarServiceError("Synthetic failure")
    await handlers.week_callback(update(data=callback(weekly, "day_0")), weekly.context)
    assert weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"] == {"retry": (0, 0), "overview": None}
    weekly.reader.side_effect = lambda first: schedule.summarize_week(weekly.events, first)
    await handlers.week_callback(update(data=callback(weekly, "overview")), weekly.context)
    assert "back" in weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [False, True])
async def test_week_and_day_show_mark_only_on_its_appointment_without_extra_action_buttons(weekly, marked):
    target = weekly.events[0]["id"]
    weekly.reader.side_effect = lambda first: schedule.summarize_week(
        weekly.events, first, no_show_ids={target} if marked else frozenset(),
    )
    weekly.daily_reader.side_effect = lambda day: schedule.summarize_week(
        weekly.events, schedule.monday_for(day), no_show_ids={target} if marked else frozenset(),
    ).days[day.weekday()]
    opened = update()
    await handlers.show_week(opened, weekly.context)
    assert (" · Пропуск" in opened.effective_message.reply_text.await_args.args[0]) is marked
    selected = update(data=callback(weekly, "day_0"))
    await handlers.week_callback(selected, weekly.context)
    rendered = selected.callback_query.edit_message_text.await_args
    buttons = [button for row in rendered.kwargs["reply_markup"].inline_keyboard for button in row]
    assert len(buttons) == 2  # The appointment card and one local way back.
    assert (" · Пропуск" in buttons[0].text) is marked
    assert "Synthetic client" not in rendered.args[0]
    assert weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"] == {"event_0": target, "overview": None}


@pytest.mark.asyncio
async def test_old_unprotected_week_message_is_replaced_with_a_protected_bound_view(weekly):
    await handlers.show_week(update(), weekly.context)
    selected = update(data=callback(weekly, "day_0"))
    selected.effective_message.has_protected_content = False
    selected.effective_message.reply_text.return_value = SimpleNamespace(message_id=51)
    await handlers.week_callback(selected, weekly.context)
    selected.callback_query.edit_message_text.assert_not_awaited()
    assert selected.effective_message.reply_text.await_args.kwargs["protect_content"] is True
    assert weekly.context.user_data[handlers.UD_ADMIN_WEEK]["message_id"] == 51
    wrong_message = update(data=callback(weekly, "overview"), message_id=50)
    weekly.reader.reset_mock()
    await handlers.week_callback(wrong_message, weekly.context)
    weekly.reader.assert_not_awaited()
    assert wrong_message.callback_query.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("with_db", [False, True])
async def test_day_from_week_fetches_only_that_day_and_preserves_weekly_return(weekly, with_db):
    if with_db:
        weekly.context.bot_data["db"] = object()
    await handlers.show_week(update(), weekly.context)
    weekly.reader.reset_mock()
    selected = update(data=callback(weekly, "day_1"))
    await handlers.week_callback(selected, weekly.context)
    options = {"db": weekly.context.bot_data["db"], "now": handlers._now()} if with_db else {}
    weekly.daily_reader.assert_awaited_once_with(MONDAY + dt.timedelta(days=1), **options)
    weekly.reader.assert_not_awaited()
    data = weekly.context.user_data[handlers.UD_ADMIN_WEEK]
    assert data["direct"] is False and "overview" in data["actions"]

    # Returning from an attendance card reloads only this same day.
    await handlers._render(selected, weekly.context, MONDAY, day=1, direct=False)
    assert weekly.daily_reader.await_count == 2
    weekly.reader.assert_not_awaited()
    await handlers.week_callback(update(data=callback(weekly, "overview")), weekly.context)
    weekly.reader.assert_awaited_once_with(MONDAY, **options)


@pytest.mark.asyncio
async def test_direct_day_crosses_week_boundary_and_rejects_old_navigation(weekly):
    sunday = MONDAY + dt.timedelta(days=6)
    await handlers.show_day(update(), weekly.context, sunday)
    old = callback(weekly, "day_next")
    forward = update(data=old)
    assert await handlers.week_callback(forward, weekly.context) is State.ADMIN_PANEL
    weekly.daily_reader.assert_awaited_with(sunday + dt.timedelta(days=1))
    data = weekly.context.user_data[handlers.UD_ADMIN_WEEK]
    assert data["week_start"] == "2030-01-14" and data["day"] == 0
    assert "back" in data["actions"] and "overview" not in data["actions"]
    assert await handlers.week_callback(update(data=old), weekly.context) is None
    assert weekly.daily_reader.await_count == 2
    await handlers.week_callback(update(data=callback(weekly, "day_prev")), weekly.context)
    weekly.daily_reader.assert_awaited_with(sunday)
    weekly.reader.assert_not_awaited()


@pytest.mark.asyncio
async def test_gaps_never_take_places_from_meetings_and_empty_days_are_grouped(weekly):
    weekly.events[:] = [event(str(i), hour=5 + 2 * i) for i in range(9)]
    opened = update()
    await handlers.show_week(opened, weekly.context)
    overview = opened.effective_message.reply_text.await_args.args[0]
    assert "сегодня" in overview and overview.count("Без клиентских встреч") == 1
    assert "Встреч: 0" not in overview and "Вс 13.01" in overview
    for action, count, gaps in (("day_0", 8, 7), ("page_1", 1, 1)):
        step = update(data=callback(weekly, action))
        await handlers.week_callback(step, weekly.context)
        output = step.callback_query.edit_message_text.await_args
        assert output.args[0].count("⏱") == gaps
        assert sum(key.startswith("event_") for key in weekly.context.user_data[handlers.UD_ADMIN_WEEK]["actions"]) == count
        assert "из 2" in output.args[0]
