"""Between-session cards through real offline routes; no real users or Calendar."""

import pytest

from appointment_bot import texts, therapy_goals as cards, goal_reminders as reminders
from appointment_bot.config import settings
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.meeting_history import ensure_profile
from test_therapy_goal_dialogs import goal_ui  # noqa: F401
from test_session_link_dialogs import CLIENT, OTHER, link_ui  # noqa: F401
from test_admin_client_card_dialogs import card_ui, open_card  # noqa: F401
from test_admin_client_search import ADMIN, button, latest_output, search_ui  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401
from test_second_reminder_dialogs import reminder_ui, open_settings, click_current  # noqa: F401


def action(app, name):
    return next(item["callback_data"] for row in app.output["reply_markup"]["inline_keyboard"] for item in row
                if item.get("callback_data", "").startswith(f"therapy_practices:{name}:"))


async def add(app):
    await app.send(texts.THERAPY_MENU_TEXT)
    labels = [button["text"] for row in app.output["reply_markup"]["keyboard"] for button in row]
    assert texts.THERAPY_PRACTICES_TEXT in labels and texts.THERAPY_GOALS_TEXT in labels
    await app.send(texts.THERAPY_PRACTICES_TEXT)
    assert "Без оценок и отчётов" in app.output["text"]
    await app.send(data=action(app, "add"))
    await app.send("Небольшой шаг")
    await app.send("PRIVATE_PRACTICE <b>обычный текст</b>")


@pytest.mark.asyncio
async def test_client_create_edit_restart_delete_and_separate_goals(goal_ui):
    async with goal_ui.application() as app:
        await add(app)
        assert app.state is State.THERAPY_PRACTICES
        assert "Добавил: вы" in app.output["text"]
        assert app.output.get("parse_mode") is None and app.output["protect_content"]
        assert app.output["link_preview_options"]["is_disabled"]
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "description"))
        await app.send("Уточнённое описание")
        await app.send(texts.THERAPY_GOALS_TEXT)
        assert "Целей пока нет" in app.output["text"]
    async with goal_ui.application() as app:
        await app.send(data="therapy_practices:open")
        assert "Уточнённое описание" in app.output["text"]
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "delete"))
        confirm = action(app, "delete_confirm")
        await app.send(data=confirm)
        await app.send(data=confirm)
        assert cards.view(goal_ui.db, CLIENT, CLIENT, kind="practices")[2] == ()
        await app.send(data=action(app, "exit"))
        assert app.state is State.THERAPY_MENU
        assert c.UD_THERAPY_GOALS not in app.app.user_data[CLIENT]


@pytest.mark.asyncio
async def test_cross_category_foreign_and_stale_buttons_cannot_mutate(goal_ui):
    async with goal_ui.application() as app:
        await add(app)
        await app.send(data=action(app, "edit"))
        delete = action(app, "delete")
        await app.send(data=delete, user_id=OTHER)
        await app.send(data=delete.replace("therapy_practices:", "therapy_goals:"))
        assert app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["stage"] == "edit"
        await app.send(data=delete)
        confirm = action(app, "delete_confirm")
        await app.send(texts.THERAPY_GOALS_TEXT)
        await app.send(data=confirm)
        assert len(cards.view(goal_ui.db, CLIENT, CLIENT, kind="practices")[2]) == 1
        assert app.state is State.THERAPY_GOALS
        await app.send(texts.THERAPY_PRACTICES_TEXT)
        await app.send(data=action(app, "add"))
        await app.send("Не сохранять черновик")
        await app.send("/start")
        assert c.UD_THERAPY_GOALS not in app.app.user_data[CLIENT]
        assert len(cards.view(goal_ui.db, CLIENT, CLIENT, kind="practices")[2]) == 1


@pytest.mark.asyncio
async def test_opt_in_is_separate_and_off_keeps_cards(goal_ui):
    async with goal_ui.application() as app:
        await add(app)
        await app.send(data=action(app, "settings"))
        assert "Выключены" in app.output["text"]
        await app.send(data=action(app, "schedule"))
        await app.send(data=action(app, "day_2"))
        await app.send("20:15")
        await app.send(data=action(app, "save_schedule"))
        pref = reminders.read_preference(goal_ui.db, CLIENT, kind="practices")
        assert (pref["mask"], pref["minute"]) == (4, 1215)
        assert reminders.read_preference(goal_ui.db, CLIENT)["mask"] == 0
        await app.send(data=action(app, "off"))
        assert reminders.read_preference(goal_ui.db, CLIENT, kind="practices")["mask"] == 0
        await app.send(data=action(app, "pref_back"))
        assert "PRIVATE_PRACTICE" in app.output["text"]


@pytest.mark.asyncio
async def test_general_reminder_settings_return_to_same_parent(reminder_ui):
    from test_second_reminder_dialogs import CLIENT as USER
    with reminder_ui.db.get_session() as session, session.begin():
        ensure_profile(session, USER)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await click_current(app, "open:practices")
        assert app.state is State.THERAPY_PRACTICES
        assert "Напоминания о практиках" in app.output["text"]
        await app.send(data=action(app, "pref_back"))
        assert app.state is State.SETTING_REMINDER


@pytest.mark.asyncio
async def test_therapist_can_create_from_card_client_can_edit(card_ui, monkeypatch):
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", ADMIN)
    with card_ui.db.get_session() as session, session.begin():
        ensure_profile(session, 3006)
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:practices:"))
        assert app.state() is State.THERAPY_PRACTICES
        await app.send(data=button(app, "therapy_practices:add:"))
        await app.send("Наблюдение")
        await app.send("Попробовать замечать небольшие изменения")
        assert "Добавил: терапевт" in latest_output(app)["text"]
        assert "Дата добавления: " in latest_output(app)["text"]
        assert "therapy_practices:settings:" not in str(latest_output(app))
        await app.send(data=button(app, "therapy_practices:exit:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
    generation, _, items = cards.view(card_ui.db, 3006, 3006, kind="practices")
    item = items[0]
    updated = cards.save(card_ui.db, 3006, 3006, kind="practices", generation=generation, goal_id=item.goal_id,
                        version=item.version, title=item.title, description="Уточнение клиента")
    assert updated.created_role == "therapist"
