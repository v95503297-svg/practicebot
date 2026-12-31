"""Independent reminder editors through real PTB routes and private SQLite writes."""

from contextlib import asynccontextmanager
from dataclasses import replace
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import bot_keyboards, client_card, google_calendar_client, statistics, texts
from appointment_bot.config import settings
from appointment_bot.broadcast_audience import select_recipients
from appointment_bot.client_admin import ClientAdminRepository
from appointment_bot.containers import Container
from appointment_bot.database_models import Client, MeetingHistoryProfile
from appointment_bot.handlers import reminder_handlers as handlers, start_handlers
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler, register_update_guards
from appointment_bot.next_booking_reminders import read_preference
from appointment_bot.repositories import DatabaseOperationError
from scenario_support import _clone_scenario_database
from test_admin_absence_dialogs import Driver
from test_menu_scenarios import OfflineTelegramRequest


CLIENT, OTHER = 101, 202
PAIR_TEXT = "за 24 ч. и за 1 ч."


class ReminderDriver(Driver):
    @property
    def state(self):
        return self.conversation._conversations.get((CLIENT, CLIENT))

    async def send(self, text=None, *, user_id=CLIENT, **kwargs):
        return await super().send(text, user_id=user_id, **kwargs)


@pytest.fixture
def reminder_ui(tmp_path, migrated_scenario_template, monkeypatch):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "second-reminder.sqlite3")
    monkeypatch.setattr(settings, "ADMIN_IDS", [1001])
    with db.get_session() as session:
        session.add_all([Client(chat_id=CLIENT, name="Первый синтетический клиент", reminder_hours=3),
                         Client(chat_id=OTHER, name="Другой синтетический клиент", reminder_hours=6)])
        session.commit()
    denied = AsyncMock(side_effect=AssertionError("Reminder settings must not read Calendar"))
    monkeypatch.setattr(google_calendar_client, "get_valid_token", denied)
    container = Container()
    container.db.override(db)
    originals = {name: function for name, function in vars(handlers).items() if inspect.isfunction(function)}
    container.wire(modules=[handlers])

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=db, di_container=container)
        conversation = build_conversation_handler()
        register_update_guards(app, db)
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))

        async def on_error(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(on_error)
        async with app:
            yield ReminderDriver(app, conversation, request, errors)
        assert not errors and not request.unexpected

    try:
        yield SimpleNamespace(db=db, application=application, container=container)
        denied.assert_not_awaited()
    finally:
        container.unwire()
        for name, function in originals.items():
            setattr(handlers, name, function)
        db.engine.dispose()


def stored(ui, chat_id=CLIENT):
    with ui.db.get_session() as session:
        client = session.get(Client, chat_id)
        return (client.reminder_hours, client.second_reminder_hours) if client else None


def set_pair(ui, primary=24, secondary=1):
    with ui.db.get_session() as session:
        client = session.get(Client, CLIENT)
        client.reminder_hours, client.second_reminder_hours = primary, secondary
        session.commit()


def unit_update(ui, *, text=None, callback=None, chat_id=CLIENT):
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    query = SimpleNamespace(data=callback, message=message, answer=AsyncMock(),
                            edit_message_text=AsyncMock()) if callback is not None else None
    update = SimpleNamespace(message=None if query else message, callback_query=query,
                             effective_message=message, effective_user=SimpleNamespace(id=chat_id),
                             effective_chat=SimpleNamespace(id=chat_id, type="private"))
    context = SimpleNamespace(user_data={}, bot_data={"db": ui.db, "di_container": ui.container},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    return update, context, message, query


async def open_settings(app):
    await app.send(texts.SET_REMINDER_TEXT)
    assert app.state is State.SETTING_REMINDER


def current_button(app, action):
    token = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"]
    expected = f"reminder:{token}:{action}"
    buttons = [button for row in app.output["reply_markup"]["inline_keyboard"] for button in row]
    assert any(button.get("callback_data") == expected for button in buttons), expected
    return app.button(expected)


async def click_current(app, action):
    data, message_id = current_button(app, action)
    await app.send(data=data, message_id=message_id)
    return data, message_id


def assert_dashboard(app, primary, secondary):
    assert app.state is State.SETTING_REMINDER
    context = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]
    assert context["slot"] is None
    assert context["section"] is None
    buttons = [button for row in app.output["reply_markup"]["inline_keyboard"] for button in row]
    for slot, hours in ((1, primary), (2, secondary)):
        description = "за 15 мин." if hours == 0.25 else f"за {hours} ч." if hours else "выключено"
        label = f"🔔 Напоминание {slot} · " + description
        assert not any(button["text"] == label for button in buttons)
    assert {"text": texts.SESSION_REMINDERS_TEXT,
            "callback_data": f"reminder:{context['token']}:open:session"} in buttons
    assert {"text": texts.NEXT_BOOKING_REMINDER_TEXT,
            "callback_data": f"reminder:{context['token']}:open:next"} in buttons
    assert len(buttons) == 6
    assert "о назначенной встрече" in app.output["text"]
    assert "после встречи нет ни следующей записи, ни регулярного расписания" in app.output["text"]
    current_button(app, "off_all")
    current_button(app, "open:next")
    current_button(app, "open:goals")
    current_button(app, "open:practices")
    current_button(app, "back")


def assert_session_dashboard(app, primary, secondary):
    assert app.state is State.SETTING_REMINDER
    context = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]
    assert context["slot"] is None and context["section"] == "session"
    buttons = [button for row in app.output["reply_markup"]["inline_keyboard"] for button in row]
    for slot, hours in ((1, primary), (2, secondary)):
        description = "за 15 мин." if hours == 0.25 else f"за {hours} ч." if hours else "выключено"
        assert {"text": f"🔔 Напоминание {slot} · {description}",
                "callback_data": f"reminder:{context['token']}:open:{slot}"} in buttons
    assert len(buttons) == 3
    assert texts.SESSION_REMINDERS_TEXT in app.output["text"]
    assert "До назначенной встречи" in app.output["text"]
    current_button(app, "back")


async def open_slot(app, slot):
    if app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS].get("section") is None:
        await click_current(app, "open:session")
    previous_token = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"]
    await click_current(app, f"open:{slot}")
    assert app.state is State.SETTING_REMINDER
    context = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]
    assert context["slot"] == slot
    assert context["section"] == "session"
    assert context["token"] != previous_token
    assert f"Напоминание {slot}" in app.output["text"]
    data, _ = current_button(app, "minutes:15")
    buttons = [button for row in app.output["reply_markup"]["inline_keyboard"] for button in row]
    assert any(button["text"].removeprefix("✓ ") == "За 15 мин." and button["callback_data"] == data
               for button in buttons)
    checked = [button["callback_data"] for button in buttons if button["text"].startswith("✓ ")]
    assert len(checked) == 1
    assert (checked == [data]) == ("Сейчас: за 15 мин" in app.output["text"])
    for hours in (1, 2, 3, 6, 12, 24):
        current_button(app, f"hours:{hours}")
    current_button(app, "off")
    current_button(app, "back")


def assert_main_menu(app):
    assert app.state is State.CHOOSING
    assert app.output["reply_markup"] == bot_keyboards.main_menu_keyboard(CLIENT).to_dict()
    assert c.UD_REMINDER_SETTINGS not in app.app.user_data[CLIENT]


def assert_profile_settings(app):
    assert app.state is State.EDIT_INFO_MENU
    assert app.output["reply_markup"] == bot_keyboards.info_menu_keyboard().to_dict()
    assert texts.PROFILE_SETTINGS_TEXT in app.output["text"]
    assert c.UD_REMINDER_SETTINGS not in app.app.user_data[CLIENT]
    assert app.app.user_data[CLIENT][c.UD_NAME] == "Первый синтетический клиент"


@pytest.mark.asyncio
async def test_nested_next_booking_settings_return_through_reminders_and_preserve_other_preferences(reminder_ui):
    set_pair(reminder_ui)
    with reminder_ui.db.get_session() as session, session.begin():
        session.add(MeetingHistoryProfile(chat_id=CLIENT, generation=f"{CLIENT:032x}",
                                          created_at=1, legacy_import_allowed=0))
        other_next_hours = session.get(Client, OTHER).next_booking_hours
    async with reminder_ui.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert_profile_settings(app)
        settings_buttons = [button["text"] for row in app.output["reply_markup"]["keyboard"] for button in row]
        assert texts.NEXT_BOOKING_REMINDER_TEXT not in settings_buttons
        await open_settings(app)
        assert_dashboard(app, 24, 1)
        previous_token = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"]
        await click_current(app, "open:next")
        assert app.state is State.NEXT_BOOKING_REMINDER
        assert c.UD_REMINDER_SETTINGS not in app.app.user_data[CLIENT]
        next_token = app.app.user_data[CLIENT][c.UD_NEXT_BOOKING_REMINDER]["token"]
        await app.click(f"next_booking:{next_token}:set:48")
        assert read_preference(reminder_ui.db, CLIENT)[0] == 48
        assert stored(reminder_ui) == (24, 1)
        assert stored(reminder_ui, OTHER) == (6, None)
        await app.click("next_booking:reminders")
        assert_dashboard(app, 24, 1)
        assert c.UD_NEXT_BOOKING_REMINDER not in app.app.user_data[CLIENT]
        assert app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"] != previous_token
        await click_current(app, "back")
        assert_profile_settings(app)
        assert c.UD_NEXT_BOOKING_REMINDER not in app.app.user_data[CLIENT]
        assert "Напомнить записаться снова: Через 2 дня" in app.output["text"]
    with reminder_ui.db.get_session() as session:
        assert session.get(Client, OTHER).next_booking_hours == other_next_hours


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["next", "reminders"])
async def test_old_reminder_editor_cannot_write_after_nested_next_booking_navigation(reminder_ui, destination):
    set_pair(reminder_ui)
    with reminder_ui.db.get_session() as session, session.begin():
        session.add(MeetingHistoryProfile(chat_id=CLIENT, generation=f"{CLIENT:032x}",
                                          created_at=1, legacy_import_allowed=0))
        other_next_hours = session.get(Client, OTHER).next_booking_hours
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        old_data, old_message = current_button(app, "off")
        await click_current(app, "back")
        assert_session_dashboard(app, 24, 1)
        await click_current(app, "back")
        await click_current(app, "open:next")
        assert app.state is State.NEXT_BOOKING_REMINDER
        assert c.UD_REMINDER_SETTINGS not in app.app.user_data[CLIENT]
        if destination == "reminders":
            await app.click("next_booking:reminders")
            assert_dashboard(app, 24, 1)
            assert c.UD_NEXT_BOOKING_REMINDER not in app.app.user_data[CLIENT]
        await app.send(data=old_data, message_id=old_message)
        assert stored(reminder_ui) == (24, 1)
        assert stored(reminder_ui, OTHER) == (6, None)
        assert read_preference(reminder_ui.db, CLIENT)[0] == 24
        if destination == "reminders":
            assert_dashboard(app, 24, 1)
            assert texts.MSG_STALE_REMINDER in app.output["text"]
    with reminder_ui.db.get_session() as session:
        assert session.get(Client, OTHER).next_booking_hours == other_next_hours


@pytest.mark.asyncio
async def test_two_editors_save_and_disable_independently_without_touching_other_client(reminder_ui):
    async with reminder_ui.application() as app:
        await open_settings(app)
        assert_dashboard(app, 3, None)
        await open_slot(app, 1)
        await click_current(app, "hours:24")
        assert stored(reminder_ui) == (24, None)
        assert_session_dashboard(app, 24, None)
        await open_slot(app, 2)
        await click_current(app, "hours:1")
        assert stored(reminder_ui) == (24, 1)
        assert_session_dashboard(app, 24, 1)
        await open_slot(app, 1)
        await click_current(app, "off")
        assert stored(reminder_ui) == (None, 1)
        assert_session_dashboard(app, None, 1)
        await open_slot(app, 2)
        await click_current(app, "off")
        assert stored(reminder_ui) == (None, None)
        assert_session_dashboard(app, None, None)
        assert stored(reminder_ui, OTHER) == (6, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [1, 2])
@pytest.mark.parametrize("hours", [0.25, 1, 2, 3, 6, 12, 24])
async def test_each_editor_accepts_all_presets_when_both_reminders_disabled(reminder_ui, slot, hours):
    set_pair(reminder_ui, None, None)
    async with reminder_ui.application() as app:
        await open_settings(app)
        assert_dashboard(app, None, None)
        await open_slot(app, slot)
        assert app.output["text"].splitlines()[1] == "Сейчас: выключено."
        await click_current(app, "minutes:15" if hours == 0.25 else f"hours:{hours}")
        expected = (hours, None) if slot == 1 else (None, hours)
        assert stored(reminder_ui) == expected
        assert_session_dashboard(app, *expected)
        assert stored(reminder_ui, OTHER) == (6, None)
        await open_slot(app, slot)
        expected_current = "Сейчас: за 15 мин." if hours == 0.25 else f"Сейчас: за {hours} ч."
        assert app.output["text"].splitlines()[1] == expected_current


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [1, 2])
async def test_fifteen_minute_preset_updates_only_selected_reminder_and_formats_confirmation(reminder_ui, slot):
    set_pair(reminder_ui, 3, 6)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, slot)
        assert "15 минут" in app.output["text"]
        assert "число часов от 1 до 24" in app.output["text"]
        await click_current(app, "minutes:15")
        expected = (0.25, 6) if slot == 1 else (3, 0.25)
        assert stored(reminder_ui) == expected
        assert_session_dashboard(app, *expected)
        assert f"Напоминание {slot}: за 15 мин. до сессии." in app.output["text"]
        assert "0.25" not in str(app.output)
        await open_slot(app, slot)
        assert app.output["text"].splitlines()[1] == "Сейчас: за 15 мин."
        await click_current(app, "back")
        assert stored(reminder_ui) == expected
        assert stored(reminder_ui, OTHER) == (6, None)


@pytest.mark.asyncio
async def test_disabling_fifteen_minute_primary_stays_off_after_reopening_application(reminder_ui):
    set_pair(reminder_ui, 0.25, 6)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        await click_current(app, "off")
        assert stored(reminder_ui) == (None, 6)
        assert_session_dashboard(app, None, 6)
    async with reminder_ui.application() as app:
        await open_settings(app)
        assert stored(reminder_ui) == (None, 6)
        assert_dashboard(app, None, 6)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot,hours,expected", [(1, "1", (1, 6)), (1, "8", (8, 6)),
    (1, "15", (15, 6)), (1, "24", (24, 6)), (2, "1", (3, 1)), (2, "8", (3, 8)),
    (2, "15", (3, 15)), (2, "24", (3, 24))])
async def test_custom_hours_update_only_selected_reminder_in_any_order(reminder_ui, slot, hours, expected):
    set_pair(reminder_ui, 3, 6)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, slot)
        await app.send(hours)
        assert stored(reminder_ui) == expected
        assert_session_dashboard(app, *expected)
        assert stored(reminder_ui, OTHER) == (6, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [1, 2])
@pytest.mark.parametrize("pair", [(24, 1), (0.25, 6), (24, 0.25)])
async def test_disabling_one_reminder_preserves_the_other(reminder_ui, slot, pair):
    set_pair(reminder_ui, *pair)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, slot)
        await click_current(app, "off")
        expected = (None, pair[1]) if slot == 1 else (pair[0], None)
        assert stored(reminder_ui) == expected
        assert_session_dashboard(app, *expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot,mode", [(1, "preset"), (2, "preset"), (1, "custom"), (2, "custom")])
async def test_duplicate_hours_rejected_without_changing_either_reminder(reminder_ui, slot, mode):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, slot)
        value = 1 if slot == 1 else 24
        if mode == "custom":
            await app.send(str(value))
        else:
            await click_current(app, f"hours:{value}")
        assert stored(reminder_ui) == (24, 1)
        assert stored(reminder_ui, OTHER) == (6, None)
        assert app.state is State.SETTING_REMINDER
        assert any(word in app.output["text"].lower() for word in ("одинаков", "совпад", "друг", "уже"))


@pytest.mark.asyncio
@pytest.mark.parametrize("hours,action", [(6, "hours:6"), (0.25, "minutes:15")])
async def test_save_checks_current_other_reminder_after_editor_was_opened(reminder_ui, hours, action):
    set_pair(reminder_ui, 24, 1)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        set_pair(reminder_ui, 24, hours)
        await click_current(app, action)
        assert stored(reminder_ui) == (24, hours)
        assert texts.MSG_DUPLICATE_REMINDER in app.output["text"]
        await click_current(app, "hours:12")
        assert stored(reminder_ui) == (12, hours)
        assert_session_dashboard(app, 12, hours)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [1, 2])
async def test_duplicate_fifteen_minute_preset_is_rejected_without_changing_pair(reminder_ui, slot):
    pair = (24, 0.25) if slot == 1 else (0.25, 6)
    set_pair(reminder_ui, *pair)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, slot)
        await click_current(app, "minutes:15")
        assert stored(reminder_ui) == pair
        assert app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["slot"] == slot
        assert texts.MSG_DUPLICATE_REMINDER in app.output["text"]
        current_button(app, "minutes:15")
        assert stored(reminder_ui, OTHER) == (6, None)


@pytest.mark.parametrize("value", [True, False, "0.25", "15", 0, -1, 25, 1.0, 0.5, float("nan"), float("inf")])
def test_direct_update_rejects_unsupported_intervals_without_changing_pair(reminder_ui, value):
    set_pair(reminder_ui)
    with pytest.raises(ValueError, match="число часов"):
        handlers._update_user_reminder_hours(reminder_ui.db, CLIENT, value, slot=1)
    assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
async def test_number_on_dashboard_requires_explicit_reminder_selection(reminder_ui):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await app.send("8")
        assert stored(reminder_ui) == (24, 1)
        assert_dashboard(app, 24, 1)
        assert "выберите" in app.output["text"].lower()


@pytest.mark.asyncio
async def test_session_group_explains_both_reminders_and_requires_explicit_editor(reminder_ui):
    set_pair(reminder_ui, 0.25, None)
    async with reminder_ui.application() as app:
        await open_settings(app)
        assert_dashboard(app, 0.25, None)
        await click_current(app, "open:session")
        assert_session_dashboard(app, 0.25, None)
        await app.send("6")
        assert_session_dashboard(app, 0.25, None)
        assert stored(reminder_ui) == (0.25, None)
        await click_current(app, "back")
        assert_dashboard(app, 0.25, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["open:next", "off_all", "hours:6"])
async def test_session_group_cannot_reuse_root_or_editor_actions(reminder_ui, action):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await click_current(app, "open:session")
        token = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"]
        await app.send(data=f"reminder:{token}:{action}")
        assert_dashboard(app, 24, 1)
        assert texts.MSG_STALE_REMINDER in app.output["text"]
        assert stored(reminder_ui) == (24, 1)
        assert c.UD_CLIENT_DATA not in app.app.user_data[CLIENT]


@pytest.mark.asyncio
async def test_reopening_settings_reads_updated_database_not_cached_chat_state(reminder_ui):
    async with reminder_ui.application() as app:
        await open_settings(app)
        await click_current(app, "back")
        set_pair(reminder_ui)
        await open_settings(app)
        assert_dashboard(app, 24, 1)
        assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", [texts.SET_REMINDER_TEXT, "🔔 Настроить напоминания"])
async def test_legacy_and_current_entry_back_keep_pair_and_open_profile_settings(reminder_ui, label):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await app.send(label)
        assert app.state is State.SETTING_REMINDER
        app.app.user_data[CLIENT][c.UD_NAME] = "Устаревшее имя в состоянии чата"
        await app.send(data="set_reminder:back")
        assert_profile_settings(app)
        assert "Устаревшее имя" not in app.output["text"]
        assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT])
@pytest.mark.parametrize("slot", [None, 1, 2])
async def test_text_back_clears_editor_without_changing_settings(reminder_ui, value, slot):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        if slot is not None:
            await open_slot(app, slot)
        await app.send(value)
        if slot is not None:
            assert_session_dashboard(app, 24, 1)
            await app.send(value)
            assert_dashboard(app, 24, 1)
            await app.send(value)
        assert_profile_settings(app)
        assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", [1, 2])
async def test_inline_back_leaves_editor_then_returns_to_profile_settings(reminder_ui, slot):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, slot)
        await click_current(app, "back")
        assert_session_dashboard(app, 24, 1)
        await click_current(app, "back")
        assert_dashboard(app, 24, 1)
        await click_current(app, "back")
        assert_profile_settings(app)
        assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
async def test_back_from_uneditable_old_message_still_restores_menu_without_mutation(reminder_ui):
    set_pair(reminder_ui)
    update, context, message, query = unit_update(reminder_ui, callback="set_reminder:back")
    query.edit_message_text.side_effect = BadRequest("Message can no longer be edited")
    result = await handlers.handle_reminder_hour_selection(update, context, db=reminder_ui.db)
    assert result is State.EDIT_INFO_MENU
    assert message.reply_text.await_args.kwargs["reply_markup"] == bot_keyboards.info_menu_keyboard()
    assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
async def test_uneditable_expired_button_can_send_current_dashboard_without_mutation(reminder_ui):
    set_pair(reminder_ui)
    update, context, message, query = unit_update(reminder_ui, callback="set_reminder:24_1")
    query.edit_message_text.side_effect = BadRequest("Message can no longer be edited")
    result = await handlers.handle_reminder_hour_selection(update, context, db=reminder_ui.db)
    assert result is State.SETTING_REMINDER
    assert context.user_data[c.UD_REMINDER_SETTINGS]["slot"] is None
    labels = [button.text for row in message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
              for button in row]
    assert texts.SESSION_REMINDERS_TEXT in labels
    assert not any("Напоминание 1" in label or "Напоминание 2" in label for label in labels)
    assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["set_reminder:back", "set_reminder:24_1"])
async def test_inaccessible_message_and_expired_answer_still_restore_safe_navigation(reminder_ui, callback):
    set_pair(reminder_ui)
    update, context, _message, query = unit_update(reminder_ui, callback=callback)
    update.effective_message = None
    query.edit_message_text.side_effect = TypeError("Message is inaccessible")
    query.answer.side_effect = BadRequest("Query is too old")
    result = await handlers.handle_reminder_hour_selection(update, context, db=reminder_ui.db)
    if callback.endswith(":back"):
        assert result is State.EDIT_INFO_MENU
        expected = bot_keyboards.info_menu_keyboard()
        assert c.UD_REMINDER_SETTINGS not in context.user_data
    else:
        assert result is State.SETTING_REMINDER
        view = context.user_data[c.UD_REMINDER_SETTINGS]
        assert view["slot"] is None
        expected = bot_keyboards.reminders_keyboard(view["token"])
    assert context.bot.send_message.await_args.kwargs["reply_markup"] == expected
    assert stored(reminder_ui) == (24, 1)
    assert stored(reminder_ui, OTHER) == (6, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["set_reminder:0", "set_reminder:1", "set_reminder:6",
    "set_reminder:15", "set_reminder:0.25", "set_reminder:24", "set_reminder:24_1",
    "set_reminder:-1", "set_reminder:25", "set_reminder:24_2",
    "set_reminder:24_1:extra", "set_reminder:no", "set_reminder:"])
async def test_legacy_callbacks_expire_and_reopen_current_dashboard_without_writes(reminder_ui, callback):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        await app.send(data=callback)
        assert stored(reminder_ui) == (24, 1)
        assert_dashboard(app, 24, 1)
        assert "устарела" in app.output["text"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["open:0", "open:3", "hours:no",
    "hours:0.25", "minutes:0.25", "minutes:1", "minutes:30", "minutes:015", "minutes:15:extra",
    "hours:24:extra", "off:1", "unknown", ""])
async def test_malformed_current_callbacks_do_not_write_and_reopen_dashboard(reminder_ui, action):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        token = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"]
        await app.send(data=f"reminder:{token}:{action}")
        assert stored(reminder_ui) == (24, 1)
        assert_dashboard(app, 24, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [0, 25, 100])
async def test_out_of_range_hour_button_keeps_selected_editor_without_writes(reminder_ui, hours):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        token = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"]
        await app.send(data=f"reminder:{token}:hours:{hours}")
        assert stored(reminder_ui) == (24, 1)
        assert app.state is State.SETTING_REMINDER
        assert app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["slot"] == 1
        assert texts.MSG_INVALID_REMINDER_HOURS in app.output["text"]
        current_button(app, "hours:6")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["minutes:15", "hours:6", "off"])
async def test_mutating_callback_with_dashboard_token_does_not_select_a_slot(reminder_ui, action):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        token = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]["token"]
        await app.send(data=f"reminder:{token}:{action}")
        assert stored(reminder_ui) == (24, 1)
        assert_dashboard(app, 24, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("after", ["save", "reenter", "other_editor"])
@pytest.mark.parametrize("action", ["minutes:15", "hours:6"])
async def test_stale_editor_token_cannot_change_settings_after_navigation(reminder_ui, after, action):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        old_data, old_message = current_button(app, action)
        expected = (24, 1)
        if after == "save":
            await click_current(app, "hours:12")
            expected = (12, 1)
        elif after == "reenter":
            await app.send(texts.BACK_BUTTON_TEXT)
            await open_settings(app)
        else:
            await click_current(app, "back")
            await open_slot(app, 2)
        await app.send(data=old_data, message_id=old_message)
        assert stored(reminder_ui) == expected
        assert_dashboard(app, *expected)
        assert "устарела" in app.output["text"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["-1", "0", "25", "24_1", "0.25", "15 мин.", "1.5", "hello"])
async def test_invalid_custom_input_preserves_pair(reminder_ui, value):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        await app.send(value)
        assert app.state is State.SETTING_REMINDER
        assert stored(reminder_ui) == (24, 1)
        assert texts.MSG_INVALID_REMINDER_HOURS in app.output["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["preset", "off", "custom"])
async def test_profile_removed_during_edit_cannot_be_recreated_by_reminder_settings(reminder_ui, mode):
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 2)
        with reminder_ui.db.get_session() as session:
            session.delete(session.get(Client, CLIENT))
            session.commit()
        if mode == "custom":
            await app.send("8")
        else:
            await click_current(app, "hours:6" if mode == "preset" else "off")
        assert_main_menu(app)
        assert any(texts.MSG_ERROR_CRITICAL_NO_USER_NAME in call["parameters"].get("text", "")
                   for call in app.request.calls)
        assert stored(reminder_ui) is None
        assert stored(reminder_ui, OTHER) == (6, None)


@pytest.mark.asyncio
async def test_missing_profile_cannot_enter_reminder_editor(reminder_ui):
    with reminder_ui.db.get_session() as session:
        session.delete(session.get(Client, CLIENT))
        session.commit()
    async with reminder_ui.application() as app:
        await app.send(texts.SET_REMINDER_TEXT)
        assert_main_menu(app)
        assert any(texts.MSG_ERROR_CRITICAL_NO_USER_NAME in call["parameters"].get("text", "")
                   for call in app.request.calls)
        assert stored(reminder_ui) is None


@pytest.mark.asyncio
async def test_database_read_failure_restores_main_menu_and_clears_context(reminder_ui, monkeypatch):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        def fail_read(*_args, **_kwargs):
            raise DatabaseOperationError("Synthetic unavailable database")
        monkeypatch.setattr(handlers, "_current_reminders", fail_read)
        await click_current(app, "open:session")
        assert_main_menu(app)
        assert any(texts.MSG_REMINDER_DB_ERROR in call["parameters"].get("text", "")
                   for call in app.request.calls)
        assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["preset", "custom"])
async def test_database_save_failure_keeps_settings_and_reports_recoverable_error(reminder_ui, monkeypatch, mode):
    set_pair(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        def fail_save(*_args, **_kwargs):
            raise DatabaseOperationError("Synthetic unavailable database")
        monkeypatch.setattr(handlers, "_update_user_reminder_hours", fail_save)
        if mode == "custom":
            await app.send("8")
        else:
            await click_current(app, "hours:6")
        assert stored(reminder_ui) == (24, 1)
        assert app.state is State.SETTING_REMINDER
        assert any(word in app.output["text"].lower() for word in ("не удалось", "ошибк", "позже"))


@pytest.mark.asyncio
async def test_old_pair_button_after_restart_cannot_change_settings_silently(reminder_ui):
    async with reminder_ui.application() as app:
        await app.send(data="set_reminder:24_1")
        assert stored(reminder_ui) == (3, None)


@pytest.mark.asyncio
async def test_client_open_editor_does_not_overwrite_interval_changed_by_therapist(reminder_ui):
    from appointment_bot import session_reminder_preferences as preferences

    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        assert preferences.set_interval(reminder_ui.db, CLIENT, 6, slot=1)
        await app.send("8")
        assert "уже изменилась" in app.output["text"]
        assert stored(reminder_ui) == (6, None)
        await app.send("8")
        assert stored(reminder_ui) == (8, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["minutes:15", "hours:24"])
async def test_editor_button_after_restart_cannot_change_settings_silently(reminder_ui, action):
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        data, message_id = current_button(app, action)
    async with reminder_ui.application() as app:
        await app.send(data=data, message_id=message_id)
        assert stored(reminder_ui) == (3, None)
        assert app.output["reply_markup"] == bot_keyboards.main_menu_keyboard(CLIENT).to_dict()
        assert c.UD_REMINDER_SETTINGS not in app.app.user_data[CLIENT]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["minutes:15", "hours:24"])
async def test_one_clients_editor_token_cannot_write_another_clients_settings(reminder_ui, action):
    async with reminder_ui.application() as app:
        await open_settings(app)
        await open_slot(app, 1)
        data, message_id = current_button(app, action)
        await app.send(texts.SET_REMINDER_TEXT, user_id=OTHER)
        await app.send(data=data, message_id=message_id, user_id=OTHER)
        assert stored(reminder_ui) == (3, None)
        assert stored(reminder_ui, OTHER) == (6, None)
        assert app.app.user_data[OTHER][c.UD_REMINDER_SETTINGS]["slot"] is None
        view = app.app.user_data[OTHER][c.UD_REMINDER_SETTINGS]
        await app.send(data=f"reminder:{view['token']}:open:session", user_id=OTHER)
        assert "за 6 ч." in str(app.output["reply_markup"])


@pytest.mark.asyncio
async def test_client_profile_settings_show_pair_and_keep_snapshot_compatibility(reminder_ui):
    set_pair(reminder_ui)
    snapshot = statistics.client_snapshot(reminder_ui.db, CLIENT)
    assert (snapshot.reminder_hours, snapshot.second_reminder_hours) == (24, 1)
    assert statistics.ClientSnapshot(3, None, None).second_reminder_hours is None
    async with reminder_ui.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert_profile_settings(app)
        assert "Напоминание 1: за 24 ч. до встречи" in app.output["text"]
        assert "Напоминание 2: за 1 ч. до встречи" in app.output["text"]
        assert stored(reminder_ui) == (24, 1)


@pytest.mark.asyncio
async def test_client_card_shows_pair_without_widening_authorization_profile(reminder_ui, monkeypatch):
    set_pair(reminder_ui)
    monkeypatch.setattr(client_card.calendar, "get_raw_user_appointments", AsyncMock(return_value=[]))
    data = await client_card.load(reminder_ui.db, 1001, CLIENT)
    assert data["second_reminder_hours"] == 1
    assert set(data["client"]) == {"chat_id", "name", "telegram_contact", "reminder_hours"}
    assert PAIR_TEXT in client_card.render(data)
    assert stored(reminder_ui) == (24, 1)


def test_second_reminder_change_invalidates_only_relevant_deletion_snapshots(reminder_ui):
    with reminder_ui.db.get_session() as session:
        session.get(Client, CLIENT).reminder_hours = 24
        session.commit()
        before = {target: ClientAdminRepository(session).snapshot(target) for target in (None, CLIENT, OTHER)}
    set_pair(reminder_ui)
    with reminder_ui.db.get_session() as session:
        after = {target: ClientAdminRepository(session).snapshot(target) for target in (None, CLIENT, OTHER)}
    for target in (None, CLIENT):
        assert before[target].fingerprint != after[target].fingerprint
        assert before[target].count == after[target].count
        assert before[target].target_chat_id == after[target].target_chat_id
    assert before[OTHER] == after[OTHER]


def test_second_reminder_change_is_part_of_broadcast_recipient_snapshot(reminder_ui):
    with reminder_ui.db.get_session() as session:
        session.get(Client, CLIENT).reminder_hours = 24
        session.commit()
        before = select_recipients(session, (CLIENT, OTHER))
    set_pair(reminder_ui)
    with reminder_ui.db.get_session() as session:
        after = select_recipients(session, (CLIENT, OTHER))
    assert before != after
    assert after[0] == replace(before[0], second_reminder_hours=1)
    assert after[1] == before[1]
    assert tuple(item.chat_id for item in before) == tuple(item.chat_id for item in after) == (CLIENT, OTHER)
