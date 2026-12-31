"""Real offline conversation routing for client and therapist follow-up settings."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import CallbackQuery, Chat, InaccessibleMessage, Update, User
from telegram.warnings import PTBUserWarning

from appointment_bot import texts
from appointment_bot.database_models import Client, MeetingHistoryProfile
from appointment_bot.handlers import constants as c, next_booking_handlers as handlers
from appointment_bot.handlers.states import State
from appointment_bot.next_booking_reminders import read_preference, set_preference
from appointment_bot.repositories import ClientRepository
from test_session_link_dialogs import CLIENT, OTHER, link_ui  # noqa: F401
from test_admin_client_card_dialogs import card_ui, open_card  # noqa: F401
from test_admin_client_search import button, search_ui  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401
from test_menu_scenarios import menu_scene  # noqa: F401


@pytest.fixture
def preferences_ui(link_ui):
    with link_ui.db.get_session() as session, session.begin():
        for client_id in (CLIENT, OTHER):
            session.add(MeetingHistoryProfile(chat_id=client_id, generation=f"{client_id:032x}",
                created_at=1, legacy_import_allowed=0))
    return link_ui


def selection(app, value):
    return next(button["callback_data"] for row in app.output["reply_markup"]["inline_keyboard"] for button in row
                if button.get("callback_data", "").endswith(":set:" + str(value)))


@pytest.mark.asyncio
@pytest.mark.parametrize("label", [texts.NEXT_BOOKING_REMINDER_TEXT, texts.LEGACY_NEXT_BOOKING_REMINDER_TEXT])
async def test_default_menu_all_delays_off_restart_and_single_back(preferences_ui, label):
    ui = preferences_ui
    async with ui.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert "Напомнить записаться снова: Через 1 день" in app.output["text"]
        await app.send(label)
        assert app.state is State.NEXT_BOOKING_REMINDER and app.reply_keyboard is None
        assert texts.NEXT_BOOKING_REMINDER_TEXT in app.output["text"]
        assert "после завершившейся сессии" in app.output["text"]
        assert "нет следующей записи и регулярного расписания" in app.output["text"]
        assert "21:00 до 09:00" in app.output["text"]
        assert "Сейчас: Через 1 день" in app.output["text"]
        for hours in (12, 48, 72, 168, 24):
            await app.send(data=selection(app, hours))
            assert read_preference(ui.db, CLIENT)[0] == hours
            assert read_preference(ui.db, OTHER)[0] == 24
        await app.send(data=selection(app, "off"))
        assert read_preference(ui.db, CLIENT)[0] is None
        await app.send(data="next_booking:settings")
        assert app.state is State.EDIT_INFO_MENU
        assert "Напомнить записаться снова: выключено" in app.output["text"]
        assert c.UD_NEXT_BOOKING_REMINDER not in app.app.user_data[CLIENT]
    async with ui.application() as restarted:
        await restarted.send(texts.NEXT_BOOKING_REMINDER_TEXT)
        assert "Сейчас: выключено" in restarted.output["text"]
    with ui.db.get_session() as session:
        client = session.get(Client, CLIENT)
        assert client.reminder_hours == 0.25 and client.second_reminder_hours is None


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", ["back", "reminders", "main", "restart", "changed", "deleted", "other", "timeout"])
async def test_expired_and_foreign_callbacks_cannot_change_preference(preferences_ui, invalidate, monkeypatch):
    ui = preferences_ui
    async with ui.application() as app:
        await app.send(texts.NEXT_BOOKING_REMINDER_TEXT)
        old = selection(app, "off")
        if invalidate == "back": await app.send(data="next_booking:settings")
        elif invalidate == "reminders": await app.send(data="next_booking:reminders")
        elif invalidate == "main": await app.send(texts.PROFILE_MENU_TEXT)
        elif invalidate == "restart": await app.send("/start")
        elif invalidate == "timeout": app.app.user_data[CLIENT][c.UD_NEXT_BOOKING_REMINDER]["expires"] = 0
        elif invalidate == "changed":
            assert set_preference(ui.db, CLIENT, 48, expected_profile=f"{CLIENT:032x}", expected_hours=24)
        elif invalidate == "deleted":
            with ui.db.get_session() as session:
                ClientRepository(session).delete_all_user_data(CLIENT)
                ClientRepository(session).save(Client(chat_id=CLIENT, name="New profile"))
        await app.send(data=old, user_id=OTHER if invalidate == "other" else CLIENT)
        assert read_preference(ui.db, CLIENT)[0] == (48 if invalidate == "changed" else 24)
        assert read_preference(ui.db, OTHER)[0] == 24


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation", ["callback", texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT])
async def test_next_booking_back_opens_reminders_and_clears_its_editor(preferences_ui, navigation):
    async with preferences_ui.application() as app:
        await app.send(texts.NEXT_BOOKING_REMINDER_TEXT)
        assert app.output["reply_markup"]["inline_keyboard"][-1] == [
            {"text": "⬅️ К напоминаниям", "callback_data": "next_booking:reminders"},
        ]
        if navigation == "callback":
            await app.send(data="next_booking:reminders")
        else:
            await app.send(navigation)
        assert app.state is State.SETTING_REMINDER
        assert c.UD_NEXT_BOOKING_REMINDER not in app.app.user_data[CLIENT]
        view = app.app.user_data[CLIENT][c.UD_REMINDER_SETTINGS]
        assert view["slot"] is None
        assert any(button["callback_data"] == f"reminder:{view['token']}:open:next"
                   for row in app.output["reply_markup"]["inline_keyboard"] for button in row)
        assert read_preference(preferences_ui.db, CLIENT)[0] == 24


@pytest.mark.asyncio
async def test_delivered_reminder_settings_shortcut_still_opens_profile_settings(preferences_ui):
    async with preferences_ui.application() as app:
        await app.send(data="next_booking:settings")
        assert app.state is State.EDIT_INFO_MENU
        assert "Напомнить записаться снова: Через 1 день" in app.output["text"]


@pytest.mark.asyncio
async def test_next_booking_opens_from_inaccessible_reminders_message(preferences_ui):
    from appointment_bot.handlers import reminder_handlers

    query = CallbackQuery(id="offline-next-reminder",
        from_user=User(id=CLIENT, first_name="Synthetic", is_bot=False),
        chat_instance="offline", data="reminder:12345678:open:next",
        message=InaccessibleMessage(chat=Chat(id=CLIENT, type="private"), message_id=123))
    bot = SimpleNamespace(answer_callback_query=AsyncMock(), send_message=AsyncMock())
    query.set_bot(bot)
    update = Update(update_id=9000, callback_query=query)
    context = SimpleNamespace(bot=bot, bot_data={"db": preferences_ui.db},
        user_data={c.UD_REMINDER_SETTINGS: {"token": "12345678", "slot": None}})
    with pytest.warns(PTBUserWarning, match="InaccessibleMessage"):
        result = await reminder_handlers.handle_reminder_hour_selection(update, context, db=preferences_ui.db)
    assert result is State.NEXT_BOOKING_REMINDER
    assert c.UD_REMINDER_SETTINGS not in context.user_data
    assert c.UD_NEXT_BOOKING_REMINDER in context.user_data
    assert "Сейчас: Через 1 день" in bot.send_message.await_args.args[1]
    assert bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data == "next_booking:reminders"
    assert read_preference(preferences_ui.db, CLIENT)[0] == 24


@pytest.mark.asyncio
async def test_missing_profile_or_group_does_not_create_or_write(preferences_ui):
    ui = preferences_ui
    with ui.db.get_session() as session:
        ClientRepository(session).delete_all_user_data(CLIENT)
    async with ui.application() as app:
        await app.send(texts.NEXT_BOOKING_REMINDER_TEXT)
        assert "Сначала создайте профиль" in app.output["text"]
        await app.send(data="next_booking:01234567:set:off")
        await app.send(texts.NEXT_BOOKING_REMINDER_TEXT, chat_id=-100, chat_type="group")
        assert read_preference(ui.db, CLIENT) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action,state", [("book", State.DATE), ("regular", State.CHOOSING_SUB_FREQUENCY)])
async def test_reminder_buttons_enter_normal_booking_flow_without_creating_appointment(preferences_ui, monkeypatch, action, state):
    from appointment_bot.handlers import booking_handlers, subscription_handlers
    target = AsyncMock(return_value=state)
    monkeypatch.setattr(booking_handlers if action == "book" else subscription_handlers,
        "initiate_date_selection_for_booking" if action == "book" else "initiate_subscription_creation", target)
    async with preferences_ui.application() as app:
        await app.send(data="next_booking:" + action)
        assert app.state is state
        assert app.reply_keyboard is None
        assert target.await_count == 1
        assert target.call_args.args[0].effective_user.id == CLIENT


@pytest.mark.asyncio
async def test_therapist_changes_only_selected_client_and_stale_screen_cannot_override_client(card_ui):
    with card_ui.db.get_session() as session, session.begin():
        session.add(MeetingHistoryProfile(chat_id=3006, generation="a" * 32, created_at=1, legacy_import_allowed=0))
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:reminders:"))
        await app.send(data=button(app, "admin_card:next_reminder:"))
        old = button(app, "admin_card:next_hours_off:")
        assert set_preference(card_ui.db, 3006, 48, expected_profile="a" * 32, expected_hours=24)
        await app.send(data=old)
        assert read_preference(card_ui.db, 3006)[0] == 48
        await app.send(data=button(app, "admin_card:next_hours_off:"))
        assert read_preference(card_ui.db, 3006)[0] is None
        await app.send(data=button(app, "admin_card:reminders:"))
        await app.send(data=button(app, "admin_card:card:"))
        assert app.state() is State.ADMIN_CLIENT_CARD


@pytest.mark.asyncio
@pytest.mark.parametrize("action,state", [("book", State.DATE), ("regular", State.CHOOSING_SUB_FREQUENCY)])
async def test_reminder_shortcuts_use_real_injected_booking_handlers(menu_scene, action, state):
    async with menu_scene.application() as app:
        await app.send(data="next_booking:" + action)
        assert app.state is state
        assert menu_scene.database_state() == menu_scene.before
