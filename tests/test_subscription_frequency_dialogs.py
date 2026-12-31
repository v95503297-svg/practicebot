"""Recurring frequency dialogs through real PTB routes and offline API transports."""

import datetime as dt
from types import SimpleNamespace

import pytest
from scenario_support import seed_completed_meeting

from appointment_bot import google_calendar_services as calendar, texts
from appointment_bot.config import MAX_ACTIVE_BOOKINGS
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.repositories import RecurringBookingRepository
from test_subscription_pause_dialogs import pause_ui  # noqa: F401 — shared offline application fixture
from test_menu_scenarios import visible_reply_keyboard

# Offline Application deliberately has no background jobs; tests invoke scheduling explicitly.
pytestmark = pytest.mark.filterwarnings("ignore:No `JobQueue` set up:telegram.warnings.PTBUserWarning")


@pytest.fixture(autouse=True)
def prior_session(pause_ui):
    seed_completed_meeting(pause_ui.scenario)


def seed_slots(ui):
    transport = ui.scenario.calendar
    transport.add_slot("primary", days=2, hour=12)
    transport.add_slot("secondary", days=4, hour=16)
    return (transport.today + dt.timedelta(days=2)).isoformat(), (transport.today + dt.timedelta(days=4)).isoformat()


def stored_rule(ui):
    with ui.scenario.db.get_session() as session:
        return RecurringBookingRepository(session).get_by_chat_id(101)


def no_changes(ui):
    assert stored_rule(ui) is None
    assert not ui.scenario.calendar.writes


async def start(app, frequency):
    await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
    await app.send(texts.CREATE_SUBSCRIPTION_TEXT)
    assert app.state() is State.CHOOSING_SUB_FREQUENCY
    rendered = app.request.calls[-1]["parameters"]["reply_markup"]["inline_keyboard"]
    labels = [button["text"].lower() for row in rendered for button in row]
    assert any("раз в неделю" in label for label in labels)
    assert any("два раза в неделю" in label for label in labels)
    assert any("раз в две недели" in label for label in labels)
    await app.send(data=app.button(f"sub_frequency:{frequency}:"))
    assert app.state() is State.CHOOSING_SUB_DATE


async def choose(app, date, time):
    await app.send(data=f"sub_select_date:{date}")
    assert app.state() is State.CHOOSING_SUB_TIME
    await app.send(data=f"sub_time:{time}")


@pytest.mark.asyncio
@pytest.mark.parametrize("label", [texts.CREATE_SUBSCRIPTION_TEXT, texts.EDIT_SUBSCRIPTION_TEXT,
                                   texts.LEGACY_CREATE_SUBSCRIPTION_TEXT])
async def test_new_and_saved_regular_setup_buttons_open_frequency_without_writes(pause_ui, label):
    async with pause_ui.application() as app:
        await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        await app.send(label)
        assert app.state() is State.CHOOSING_SUB_FREQUENCY
        no_changes(pause_ui)


async def preview(ui, app, frequency, dates):
    await start(app, frequency)
    no_changes(ui)
    await choose(app, dates[0], "12:00")
    no_changes(ui)
    if frequency == "twice":
        assert app.state() is State.CHOOSING_SUB_DATE
        await choose(app, dates[1], "16:00")
    assert app.state() is State.CONFIRMING_SUBSCRIPTION
    no_changes(ui)
    return app.button("sub_booking:confirm:")


@pytest.mark.asyncio
async def test_twice_confirm_has_three_actions_and_can_change_either_meeting(pause_ui):
    ui = pause_ui
    dates = seed_slots(ui)
    async with ui.application() as app:
        old_confirm = await preview(ui, app, 'twice', dates)
        assert visible_reply_keyboard(app.request) is None
        rows = app.request.calls[-1]['parameters']['reply_markup']['inline_keyboard']
        assert [button['text'] for row in rows for button in row] == [
            '✅ Подтвердить расписание', 'Изменить выбор', 'Не менять расписание',
        ]
        await app.send(data=app.button('sub_booking:time:'))
        assert app.state() is State.CHOOSING_SUB_TIME
        assert app.app.user_data[101][c.UD_SUBSCRIPTION_FIRST_SELECTION]['date'] == dates[0]
        assert app.button('sub_time:restart')
        await app.send(data=app.button('sub_time:restart'))
        assert app.state() is State.CHOOSING_SUB_DATE
        assert c.UD_SUBSCRIPTION_FIRST_SELECTION not in app.app.user_data[101]
        assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in app.app.user_data[101]
        await app.send(data=old_confirm)
        no_changes(ui)


@pytest.mark.asyncio
async def test_weekly_change_returns_to_times_with_date_navigation(pause_ui):
    ui = pause_ui
    dates = seed_slots(ui)
    async with ui.application() as app:
        await preview(ui, app, 'weekly', dates)
        await app.send(data=app.button('sub_booking:time:'))
        assert app.state() is State.CHOOSING_SUB_TIME
        rows = app.request.calls[-1]['parameters']['reply_markup']['inline_keyboard']
        assert not any(b.get('callback_data') == 'sub_time:restart' for row in rows for b in row)
        await app.send(data='sub_time:back')
        assert app.state() is State.CHOOSING_SUB_DATE
        no_changes(ui)


@pytest.mark.asyncio
@pytest.mark.parametrize("frequency, interval", [("weekly", 1), ("twice", 1), ("fortnightly", 2)])
async def test_each_frequency_previews_without_writes_and_confirms_once(pause_ui, frequency, interval):
    ui = pause_ui
    dates = seed_slots(ui)
    async with ui.application() as app:
        confirm = await preview(ui, app, frequency, dates)
        preview_text = app.request.calls[-1]["parameters"]["text"]
        assert f"Общий лимит — {MAX_ACTIVE_BOOKINGS} будущих записей, включая обычные" in preview_text
        if frequency == "twice":
            assert "12:00" in preview_text and "16:00" in preview_text
            assert "Сразу создаётся первая встреча" in preview_text
        if frequency == "fortnightly":
            assert "Раз в две недели" in preview_text
        await app.send(data=confirm)

        assert app.state() is State.CHOOSING
        assert [event_id for event_id, _ in ui.scenario.calendar.writes] == ["primary"]
        rule = stored_rule(ui)
        assert (rule.day_of_week, rule.time, rule.interval_weeks) == (
            dt.date.fromisoformat(dates[0]).weekday(), "12:00", interval,
        )
        assert rule.anchor_date == dates[0]
        assert rule.second_day_of_week == (dt.date.fromisoformat(dates[1]).weekday() if frequency == "twice" else None)
        assert rule.second_time == ("16:00" if frequency == "twice" else None)
        assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in app.app.user_data[101]
        assert c.UD_SUBSCRIPTION_FIRST_SELECTION not in app.app.user_data[101]
        await app.send(data=confirm)
        assert [event_id for event_id, _ in ui.scenario.calendar.writes] == ["primary"]


@pytest.mark.asyncio
async def test_weekly_later_first_date_does_not_autobook_earlier_matching_weekday(pause_ui):
    ui = pause_ui
    transport = ui.scenario.calendar
    transport.add_slot("earlier-unselected", days=2)
    transport.add_slot("selected-first", days=9)
    transport.add_slot("next-week", days=16)
    selected = (transport.today + dt.timedelta(days=9)).isoformat()
    async with ui.application() as app:
        await start(app, "weekly")
        await choose(app, selected, "12:00")
        assert app.state() is State.CONFIRMING_SUBSCRIPTION
        await app.send(data=app.button("sub_booking:confirm:"))
        assert stored_rule(ui).anchor_date == selected
        await app.scheduler.process_recurring_bookings(SimpleNamespace(bot=app.app.bot))
        assert [event["id"] for event in await calendar.get_raw_user_appointments(101)] == [
            "selected-first", "next-week",
        ]
        assert transport.events["earlier-unselected"]["summary"] == transport.free_summary


@pytest.mark.asyncio
async def test_second_date_picker_excludes_first_day_prior_days_and_same_weekday(pause_ui):
    ui = pause_ui
    dates = seed_slots(ui)
    transport = ui.scenario.calendar
    transport.add_slot("earlier", days=1)
    transport.add_slot("same-day-other-time", days=2, hour=18)
    transport.add_slot("six-days-later", days=8)
    transport.add_slot("same-weekday-next-week", days=9)
    async with ui.application() as app:
        await start(app, "twice")
        await choose(app, dates[0], "12:00")
        assert app.state() is State.CHOOSING_SUB_DATE
        allowed = app.app.user_data[101][c.UD_SUBSCRIPTION_AVAILABLE_DATES]
        assert allowed == [dates[1], (transport.today + dt.timedelta(days=8)).isoformat()]
        for forbidden in (dates[0], (transport.today + dt.timedelta(days=9)).isoformat()):
            await app.send(data=f"sub_select_date:{forbidden}")
            assert app.state() is State.CHOOSING_SUB_DATE
            assert c.UD_SUBSCRIPTION_DATE not in app.app.user_data[101]
        no_changes(ui)


@pytest.mark.asyncio
async def test_back_from_second_times_to_second_dates_then_first_times(pause_ui):
    ui = pause_ui
    dates = seed_slots(ui)
    async with ui.application() as app:
        await start(app, "twice")
        await choose(app, dates[0], "12:00")
        await app.send(data=f"sub_select_date:{dates[1]}")
        assert app.state() is State.CHOOSING_SUB_TIME

        await app.send(data="sub_time:back")
        assert app.state() is State.CHOOSING_SUB_DATE
        assert app.app.user_data[101][c.UD_SUBSCRIPTION_FIRST_SELECTION]["date"] == dates[0]
        await app.send(data="sub_date_back")
        assert app.state() is State.CHOOSING_SUB_TIME
        assert app.app.user_data[101][c.UD_SUBSCRIPTION_DATE] == dates[0]
        assert c.UD_SUBSCRIPTION_FIRST_SELECTION not in app.app.user_data[101]
        await app.send(data="sub_time:12:00")
        assert app.state() is State.CHOOSING_SUB_DATE
        no_changes(ui)


@pytest.mark.asyncio
async def test_back_from_preview_invalidates_old_confirmation_even_after_new_preview(pause_ui):
    ui = pause_ui
    dates = seed_slots(ui)
    async with ui.application() as app:
        old_confirm = await preview(ui, app, "twice", dates)
        await app.send(data=app.button("sub_booking:time:"))
        assert app.state() is State.CHOOSING_SUB_TIME
        assert app.app.user_data[101][c.UD_SUBSCRIPTION_DATE] == dates[1]
        assert c.UD_SUBSCRIPTION_CONFIRM_TOKEN not in app.app.user_data[101]
        await app.send(data="sub_time:16:00")
        assert app.state() is State.CONFIRMING_SUBSCRIPTION
        assert app.button("sub_booking:confirm:") != old_confirm

        await app.send(data=old_confirm)
        assert app.state() is State.CHOOSING
        no_changes(ui)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["etag", "occupied"])
async def test_second_slot_changed_after_preview_does_not_book_first(pause_ui, changed):
    ui = pause_ui
    dates = seed_slots(ui)
    async with ui.application() as app:
        confirm = await preview(ui, app, "twice", dates)
        if changed == "etag":
            ui.scenario.calendar.events["secondary"]["etag"] = '"another-version"'
        else:
            await ui.scenario.booking.book_appointment(
                202, "Other synthetic client", None, ui.scenario.calendar.slot("secondary"),
            )
            ui.scenario.calendar.writes.clear()
        await app.send(data=confirm)
        assert app.state() is State.CHOOSING
        no_changes(ui)
        assert ui.scenario.calendar.events["primary"]["summary"] == ui.scenario.calendar.free_summary
        assert not await calendar.get_raw_user_appointments(101)


@pytest.mark.asyncio
async def test_no_second_date_restores_frequency_picker_without_booking_first(pause_ui):
    ui = pause_ui
    first = ui.scenario.calendar.add_slot("only-first", days=2)
    ui.scenario.calendar.add_slot("same-weekday-next-week", days=9)
    date = dt.datetime.fromisoformat(first["start"]["dateTime"]).date().isoformat()
    async with ui.application() as app:
        await start(app, "twice")
        await choose(app, date, "12:00")
        assert app.state() is State.CHOOSING_SUB_FREQUENCY
        assert c.UD_SUBSCRIPTION_FIRST_SELECTION not in app.app.user_data[101]
        no_changes(ui)


@pytest.mark.asyncio
async def test_frequency_callback_is_one_use_and_invalidated_by_restarting_flow(pause_ui):
    ui = pause_ui
    seed_slots(ui)
    async with ui.application() as app:
        await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        await app.send(texts.CREATE_SUBSCRIPTION_TEXT)
        old_frequency = app.button("sub_frequency:twice:")
        await app.send(data=old_frequency)
        await app.send(data="sub_date_back")
        assert app.state() is State.CHOOSING_SUB_FREQUENCY
        assert app.button("sub_frequency:twice:") != old_frequency
        await app.send(data=old_frequency)
        assert app.state() is State.CHOOSING
        no_changes(ui)
