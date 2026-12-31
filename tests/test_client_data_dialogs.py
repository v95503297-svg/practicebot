"""Real offline navigation for bulk actions; no Calendar or production data."""
import pytest

from appointment_bot import texts, client_data
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.meeting_history import ensure_profile
from test_therapy_goal_dialogs import goal_ui  # noqa: F401
from test_session_link_dialogs import CLIENT, OTHER, link_ui  # noqa: F401
from test_client_data import coordinator, seed
from test_second_reminder_dialogs import reminder_ui, open_settings, click_current  # noqa: F401


def action(app, name):
    return next(button["callback_data"] for row in app.output["reply_markup"]["inline_keyboard"] for button in row
                if button.get("callback_data", "").startswith(f"client_data:{name}:"))


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [texts.MY_DATA_TEXT, texts.DELETE_ME_TEXT])
async def test_new_and_legacy_entry_menu_has_no_duplicate_settings(goal_ui, caption):
    async with goal_ui.application() as app:
        await app.send(caption)
        assert app.state is State.CLIENT_DATA
        buttons = [button["text"] for row in app.output["reply_markup"]["inline_keyboard"] for button in row]
        assert buttons == [texts.EDIT_NAME_TEXT, texts.EDIT_CONTACT_TEXT,
                           "🧹 Очистить цели и практики", "🗑️ Удалить профиль", "⬅️ К настройкам"]
        assert app.reply_keyboard is None
        await app.send(data=action(app, "back"))
        assert app.state is State.EDIT_INFO_MENU
        assert c.UD_CLIENT_DATA not in app.app.user_data[CLIENT]


@pytest.mark.asyncio
@pytest.mark.parametrize("field,state", [("name", State.NAME), ("contact", State.TG_USERNAME_INPUT)])
async def test_identity_edit_requires_current_owned_private_button(goal_ui, field, state):
    async with goal_ui.application() as app:
        await app.send(texts.MY_DATA_TEXT)
        old = action(app, field)
        await app.send(data=old, user_id=OTHER)
        assert c.UD_PENDING_DETAILS not in app.app.user_data[OTHER]
        await app.send(data=old, chat_id=-100, chat_type="group")
        assert app.state is State.CLIENT_DATA
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT]
        await app.send(texts.MY_DATA_TEXT)
        await app.send(data=old)
        assert app.state is State.CLIENT_DATA and "устарела" in app.output["text"]
        await app.send(data=action(app, field))
        assert app.state is state
        assert c.UD_CLIENT_DATA not in app.app.user_data[CLIENT]
        assert app.output["protect_content"] is True
        await app.send(texts.PROFILE_MENU_TEXT)
        assert c.UD_PENDING_DETAILS not in app.app.user_data[CLIENT]


@pytest.mark.asyncio
async def test_card_clear_confirmation_back_and_duplicate_delivery(goal_ui):
    seed(goal_ui.db, CLIENT)
    async with goal_ui.application() as app:
        app.app.bot_data["scheduler_service"] = coordinator(goal_ui.db)
        await app.send(texts.MY_DATA_TEXT)
        await app.send(data=action(app, "therapy"))
        assert "Целей: 1" in app.output["text"] and "Практик: 1" in app.output["text"]
        assert "локальные копии" in app.output["text"]
        old = action(app, "confirm")
        await app.send(data=action(app, "back"))
        assert client_data.preview(goal_ui.db, CLIENT, "therapy").goals == 1
        await app.send(data=old)
        assert "устарела" in app.output["text"]
        await app.send(data=action(app, "therapy"))
        confirm = action(app, "confirm")
        await app.send(data=confirm, user_id=OTHER)
        assert client_data.preview(goal_ui.db, CLIENT, "therapy").goals == 1
        await app.send(data=confirm)
        assert "удалены" in app.output["text"]
        assert client_data.preview(goal_ui.db, CLIENT, "therapy").goals == 0
        await app.send(data=confirm)
        assert "устарела" in app.output["text"]


@pytest.mark.asyncio
async def test_restart_menu_exit_and_expired_confirmation_do_not_delete(goal_ui, monkeypatch):
    from appointment_bot.handlers import client_data_handlers as handlers
    seed(goal_ui.db, CLIENT)
    async with goal_ui.application() as app:
        app.app.bot_data["scheduler_service"] = coordinator(goal_ui.db)
        await app.send(texts.MY_DATA_TEXT)
        await app.send(data=action(app, "therapy"))
        confirm = action(app, "confirm")
        expiry = app.app.user_data[CLIENT][c.UD_CLIENT_DATA]["expires"]
        with monkeypatch.context() as patch:
            patch.setattr(handlers.time, "monotonic", lambda: expiry + 1)
            await app.send(data=confirm)
        assert "устарела" in app.output["text"]
        await app.send(data=action(app, "therapy"))
        confirm = action(app, "confirm")
        await app.send(texts.PROFILE_MENU_TEXT)
        assert c.UD_CLIENT_DATA not in app.app.user_data[CLIENT]
    async with goal_ui.application() as app:
        await app.send(data=confirm)
        assert "устарела" in app.output["text"]
    assert client_data.preview(goal_ui.db, CLIENT, "therapy").goals == 1


@pytest.mark.asyncio
async def test_profile_deletion_explains_therapy_and_goes_back_to_data(goal_ui):
    async with goal_ui.application() as app:
        await app.send(texts.MY_DATA_TEXT)
        await app.send(data=action(app, "profile"))
        assert app.state is State.DELETING_USER
        assert "цели и практики" in app.output["text"]
        assert "локальные копии" in app.output["text"]
        token = app.app.user_data[CLIENT][c.UD_PROFILE_DELETE_TOKEN]
        await app.send(data=f"delete_confirm:cancel:{token}")
        assert app.state is State.CLIENT_DATA
        assert c.UD_PROFILE_DELETE_TOKEN not in app.app.user_data[CLIENT]


@pytest.mark.asyncio
async def test_group_entry_edited_message_and_missing_coordinator_do_not_delete(goal_ui):
    seed(goal_ui.db, CLIENT)
    async with goal_ui.application() as app:
        await app.send(texts.MY_DATA_TEXT, chat_id=-100, chat_type="group")
        assert c.UD_CLIENT_DATA not in app.app.user_data.get(CLIENT, {})
        await app.send(texts.MY_DATA_TEXT, edited=True)
        assert c.UD_CLIENT_DATA not in app.app.user_data.get(CLIENT, {})
        await app.send(texts.MY_DATA_TEXT)
        await app.send(data=action(app, "therapy"))
        await app.send(data=action(app, "confirm"))
        assert "временно недоступно" in app.output["text"]
        assert client_data.preview(goal_ui.db, CLIENT, "therapy").goals == 1


@pytest.mark.asyncio
async def test_disable_all_lives_only_in_reminders_and_requires_confirmation(reminder_ui):
    from test_second_reminder_dialogs import CLIENT as user
    with reminder_ui.db.get_session() as session, session.begin():
        ensure_profile(session, user)
    seed(reminder_ui.db, user)
    before = client_data.preview(reminder_ui.db, user, "reminders")
    async with reminder_ui.application() as app:
        app.app.bot_data["scheduler_service"] = coordinator(reminder_ui.db)
        await open_settings(app)
        await click_current(app, "off_all")
        assert app.state is State.CLIENT_DATA
        assert "Уведомления о записи, отмене и переносе" in app.output["text"]
        assert "лист ожидания — без изменений" in app.output["text"]
        assert client_data.preview(reminder_ui.db, user, "reminders") == before
        await app.send(data=action(app, "back"))
        assert app.state is State.SETTING_REMINDER
        await click_current(app, "off_all")
        await app.send(data=action(app, "confirm"))
        assert app.state is State.SETTING_REMINDER
        assert "Все напоминания выключены" in app.output["text"]
        assert client_data.preview(reminder_ui.db, user, "reminders") != before
