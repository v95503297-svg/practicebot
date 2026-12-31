"""Real offline PTB navigation; no Calendar requests or real clients."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from appointment_bot import texts, therapy_goals as goals, goal_reminders
from appointment_bot.config import settings
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.meeting_history import ensure_profile
from test_session_link_dialogs import CLIENT, OTHER, link_ui  # noqa: F401
from test_admin_client_card_dialogs import card_ui, open_card  # noqa: F401
from test_admin_client_search import ADMIN, button, latest_output, search_ui  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401
from test_second_reminder_dialogs import reminder_ui, open_settings, click_current  # noqa: F401


@pytest.fixture
def goal_ui(link_ui):
    with link_ui.db.get_session() as session, session.begin():
        for user in (CLIENT, OTHER):
            ensure_profile(session, user)
    return link_ui


def action(app, name, kind="goals"):
    return next(item["callback_data"] for row in app.output["reply_markup"]["inline_keyboard"] for item in row
                if item.get("callback_data", "").startswith(f"therapy_{kind}:{name}:"))


async def add(app):
    await app.send(texts.THERAPY_MENU_TEXT)
    assert app.state is State.THERAPY_MENU
    await app.send(texts.THERAPY_GOALS_TEXT)
    await app.send(data=action(app, "add"))
    await app.send("Моя цель")
    await app.send("PRIVATE_DESCRIPTION <b>без разметки</b>")
    assert app.state is State.THERAPY_GOALS


@pytest.mark.asyncio
async def test_therapy_menu_explains_optional_storage_and_backup_limits(goal_ui):
    async with goal_ui.application() as app:
        await app.send(texts.THERAPY_MENU_TEXT)
        assert app.output["text"].count(texts.THERAPY_PRIVACY_NOTICE) == 1
        assert len(app.output["text"]) <= 500
        assert "по умолчанию выключены" in app.output["text"]
        assert app.output["protect_content"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,caption", [("goals", texts.THERAPY_GOALS_TEXT),
                                         ("practices", texts.THERAPY_PRACTICES_TEXT)])
@pytest.mark.parametrize("entry", ["text", "open", "preferences"])
async def test_direct_therapy_entry_does_not_repeat_menu_privacy_notice(goal_ui, kind, caption, entry):
    async with goal_ui.application() as app:
        await app.send(caption if entry == "text" else None,
                       data=None if entry == "text" else f"therapy_{kind}:{entry}")
        messages = [call["parameters"] for call in app.request.calls if call["method"] == "sendMessage"]
        assert messages and all(texts.THERAPY_PRIVACY_NOTICE not in item["text"] for item in messages)
        assert all(item["protect_content"] is True for item in messages)
        assert app.state is (State.THERAPY_GOALS if kind == "goals" else State.THERAPY_PRACTICES)
        assert app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["stage"] == (
            "preferences" if entry == "preferences" else "card")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,caption", [("goals", texts.THERAPY_GOALS_TEXT),
                                         ("practices", texts.THERAPY_PRACTICES_TEXT)])
async def test_privacy_notice_has_one_menu_location_not_every_navigation(goal_ui, kind, caption):
    async with goal_ui.application() as app:
        def callback(name):
            return next(item["callback_data"] for row in app.output["reply_markup"]["inline_keyboard"]
                        for item in row if item.get("callback_data", "").startswith(f"therapy_{kind}:{name}:"))

        await app.send(texts.THERAPY_MENU_TEXT)
        await app.send(caption)
        await app.send(data=callback("add"))
        assert "Не добавляйте" not in app.output["text"]
        await app.send(data=callback("view"))
        await app.send(data=callback("settings"))
        await app.send(data=callback("pref_back"))
        notices = [call["parameters"]["text"] for call in app.request.calls
                   if texts.THERAPY_PRIVACY_NOTICE in call["parameters"].get("text", "")]
        assert len(notices) == 1
        await app.send(data=callback("exit"))
        assert app.state is State.THERAPY_MENU
        assert app.output["text"].count(texts.THERAPY_PRIVACY_NOTICE) == 1
        assert app.output["text"].startswith(texts.THERAPY_MENU_TEXT)


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [texts.THERAPY_GOALS_TEXT, texts.THERAPY_PRACTICES_TEXT])
async def test_failed_entry_screen_does_not_open_an_editor(goal_ui, monkeypatch, caption):
    from appointment_bot.handlers import therapy_goal_handlers as handlers
    display = AsyncMock(return_value=False)
    monkeypatch.setattr(handlers, "_display", display)
    async with goal_ui.application() as app:
        await app.send(caption)
        assert c.UD_THERAPY_GOALS not in app.app.user_data[CLIENT]
        display.assert_awaited_once()
        assert display.call_args.args[2] == caption


@pytest.mark.asyncio
async def test_create_edit_restart_and_return_preserve_plain_private_card(goal_ui):
    async with goal_ui.application() as app:
        await add(app)
        assert "Добавил: вы" in app.output["text"]
        assert app.output.get("parse_mode") is None and app.output["protect_content"] is True
        assert app.output["link_preview_options"]["is_disabled"] is True
        assert not any(term in app.output["text"] for term in ("Согласовать", "Статус:", "Срок:"))
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "description"))
        await app.send("Новое описание")
        assert "Новое описание" in app.output["text"]
        await app.send(data=action(app, "exit"))
        assert app.state is State.THERAPY_MENU and c.UD_THERAPY_GOALS not in app.app.user_data[CLIENT]
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.CHOOSING
    async with goal_ui.application() as app:
        await app.send(texts.THERAPY_GOALS_TEXT)
        assert "Новое описание" in app.output["text"]


@pytest.mark.asyncio
async def test_draft_exit_stale_foreign_and_duplicate_buttons_do_not_write(goal_ui):
    async with goal_ui.application() as app:
        await add(app)
        await app.send(data=action(app, "edit"))
        delete = action(app, "delete")
        await app.send(data=delete, user_id=OTHER)
        assert len(goals.view(goal_ui.db, CLIENT, CLIENT)[2]) == 1
        await app.send(data=delete)
        confirm = action(app, "delete_confirm")
        await app.send(texts.PROFILE_MENU_TEXT)
        await app.send(data=confirm)
        assert app.state is State.PROFILE_MENU and len(goals.view(goal_ui.db, CLIENT, CLIENT)[2]) == 1
        await app.send(texts.THERAPY_GOALS_TEXT)
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "delete"))
        confirm = action(app, "delete_confirm")
        await app.send(data=confirm)
        await app.send(data=confirm)
        assert goals.view(goal_ui.db, CLIENT, CLIENT)[2] == ()
        await app.send(data=action(app, "add"))
        await app.send("Незаконченная цель")
        await app.send("/start")
        assert c.UD_THERAPY_GOALS not in app.app.user_data[CLIENT]
        assert goals.view(goal_ui.db, CLIENT, CLIENT)[2] == ()


@pytest.mark.asyncio
async def test_concurrent_text_edit_does_not_clobber(goal_ui):
    async with goal_ui.application() as app:
        await add(app)
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "description"))
        generation, _, found = goals.view(goal_ui.db, CLIENT, CLIENT)
        goal = found[0]
        goals.save(goal_ui.db, CLIENT, CLIENT, generation=generation, goal_id=goal.goal_id,
                   title=goal.title, description="Другая свежая редакция", version=goal.version)
        await app.send("Устаревшая редакция")
        assert "уже изменена" in app.output["text"]
        assert goals.view(goal_ui.db, CLIENT, CLIENT)[2][0].description == "Другая свежая редакция"


@pytest.mark.asyncio
async def test_groups_edited_text_and_expired_editor_do_not_save(goal_ui, monkeypatch):
    from appointment_bot.handlers import therapy_goal_handlers as handlers
    async with goal_ui.application() as app:
        await app.send(texts.THERAPY_GOALS_TEXT, chat_id=-200, chat_type="group")
        assert c.UD_THERAPY_GOALS not in app.app.user_data.get(CLIENT, {})
        await add(app)
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "description"))
        await app.send("Не сохранять отредактированное сообщение", edited=True)
        assert "PRIVATE_DESCRIPTION" in goals.view(goal_ui.db, CLIENT, CLIENT)[2][0].description
        expires = app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["expires"]
        monkeypatch.setattr(handlers.time, "monotonic", lambda: expires + 1)
        await app.send("Старый черновик")
        assert app.state is State.CHOOSING
        assert "PRIVATE_DESCRIPTION" in goals.view(goal_ui.db, CLIENT, CLIENT)[2][0].description


@pytest.mark.asyncio
async def test_multiple_cards_and_restart_button_are_safe(goal_ui):
    async with goal_ui.application() as app:
        await add(app)
        await app.send(data=action(app, "add"))
        await app.send("Вторая цель")
        await app.send("Описание второй цели")
        text = app.output["text"]
        assert "из 2" in text
        direction = "previous" if "Цель 2 из 2" in text else "next"
        await app.send(data=action(app, direction))
        assert "Моя цель" in app.output["text"]
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "delete"))
        old_confirm = action(app, "delete_confirm")
    async with goal_ui.application() as app:
        await app.send(data=old_confirm)
        assert len(goals.view(goal_ui.db, CLIENT, CLIENT)[2]) == 2
        await app.send(data="therapy_goals:open", user_id=OTHER)
        assert "PRIVATE_DESCRIPTION" not in app.output["text"]
        assert "Целей пока нет" in app.output["text"]


@pytest.mark.asyncio
async def test_reminders_default_off_configure_days_time_then_disable(goal_ui):
    async with goal_ui.application() as app:
        await app.send(data="therapy_goals:preferences")
        assert "Выключены" in app.output["text"]
        await app.send(data=action(app, "schedule"))
        await app.send(data=action(app, "save_schedule"))
        assert "хотя бы один день" in app.output["text"]
        await app.send(data=action(app, "day_0"))
        await app.send(data=action(app, "day_4"))
        await app.send("25:00")
        assert "Нужно время" in app.output["text"]
        await app.send("19:30")
        assert goal_reminders.read_preference(goal_ui.db, CLIENT)["mask"] == 0
        await app.send(data=action(app, "save_schedule"))
        pref = goal_reminders.read_preference(goal_ui.db, CLIENT)
        assert (pref["mask"], pref["minute"]) == (17, 1170)
        await app.send(data=action(app, "off"))
        assert goal_reminders.read_preference(goal_ui.db, CLIENT)["mask"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,caption,other_kind", [
    ("goals", texts.THERAPY_GOALS_TEXT, "practices"),
    ("practices", texts.THERAPY_PRACTICES_TEXT, "goals"),
])
async def test_daily_reminder_uses_chosen_local_time_and_can_be_edited(goal_ui, kind, caption, other_kind):
    from appointment_bot.client_timezones import set_timezone

    assert set_timezone(goal_ui.db, CLIENT, "Берлин")
    other = goal_reminders.read_preference(goal_ui.db, CLIENT, kind=other_kind)
    goal_reminders.set_preference(goal_ui.db, CLIENT, kind=other_kind, generation=other["generation"],
                                  version=other["version"], mask=1, minute=600)
    async with goal_ui.application() as app:
        await app.send(caption)
        await app.send(data=action(app, "settings", kind))
        assert "Каждый день" in [b["text"] for row in app.output["reply_markup"]["inline_keyboard"] for b in row]
        await app.send(data=action(app, "daily", kind))
        assert "Каждый день в 11:00 (Берлин)" in app.output["text"]
        assert ":day_" not in str(app.output["reply_markup"])
        await app.send("8:45")
        assert "Каждый день в 08:45 (Берлин)" in app.output["text"]
        assert goal_reminders.read_preference(goal_ui.db, CLIENT, kind=kind)["mask"] == 0
        await app.send(data=action(app, "save_schedule", kind))
        pref = goal_reminders.read_preference(goal_ui.db, CLIENT, kind=kind)
        assert (pref["mask"], pref["minute"], pref["zone"]) == (0b1111111, 525, "Europe/Berlin")
        assert "каждый день в 08:45" in app.output["text"]
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert "каждый день в 08:45 (Берлин)" in app.output["text"]

        await app.send(data=f"therapy_{kind}:preferences")
        assert "Изменить время" in [b["text"] for row in app.output["reply_markup"]["inline_keyboard"] for b in row]
        await app.send(data=action(app, "daily", kind))
        assert "Каждый день в 08:45 (Берлин)" in app.output["text"]
        await app.send(data=action(app, "time_1140", kind))
        await app.send(data=action(app, "save_schedule", kind))
        assert "каждый день в 19:00" in app.output["text"]
        await app.send(data=action(app, "off", kind))
        assert goal_reminders.read_preference(goal_ui.db, CLIENT, kind=kind)["mask"] == 0
        other = goal_reminders.read_preference(goal_ui.db, CLIENT, kind=other_kind)
        assert (other["mask"], other["minute"]) == (1, 600)


@pytest.mark.asyncio
async def test_general_reminders_navigation_preserves_existing_preferences(reminder_ui):
    from test_second_reminder_dialogs import CLIENT as REMINDER_CLIENT, stored
    with reminder_ui.db.get_session() as session, session.begin():
        ensure_profile(session, REMINDER_CLIENT)
    original = stored(reminder_ui)
    async with reminder_ui.application() as app:
        await open_settings(app)
        await click_current(app, "open:goals")
        assert app.state is State.THERAPY_GOALS
        assert "Выключены" in app.output["text"]
        await app.send(data=action(app, "daily"))
        await app.send(data=action(app, "settings"))
        assert goal_reminders.read_preference(reminder_ui.db, REMINDER_CLIENT)["mask"] == 0
        await app.send(data=action(app, "pref_back"))
        assert app.state is State.SETTING_REMINDER
        assert stored(reminder_ui) == original


@pytest.mark.asyncio
async def test_therapist_can_create_and_edit_from_client_card(card_ui, monkeypatch):
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", ADMIN)
    with card_ui.db.get_session() as session, session.begin():
        ensure_profile(session, 3006)
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:goals:"))
        assert app.state() is State.THERAPY_GOALS
        await app.send(data=button(app, "therapy_goals:add:"))
        await app.send("Согласованная на встрече цель")
        await app.send("Описание, без отдельного согласования")
        assert "Добавил: терапевт" in latest_output(app)["text"]
        assert "Дата добавления: " in latest_output(app)["text"]
        assert "therapy_goals:settings:" not in str(latest_output(app))
        await app.send(data=button(app, "therapy_goals:edit:"))
        await app.send(data=button(app, "therapy_goals:title:"))
        await app.send("Уточнённое название")
        await app.send(data=button(app, "therapy_goals:exit:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
    assert goals.view(card_ui.db, 3006, 3006)[2][0].title == "Уточнённое название"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
@pytest.mark.parametrize("action_name,change,admin", [
    ("edit", "profile", True),
    ("description", "recreated_profile", True),
    ("description", "card", True),
    ("title", "card", False),
    ("delete", "changed", True),
    ("text_edit", "card", False),
])
async def test_stale_editor_never_redisplays_deleted_or_changed_content(card_ui, monkeypatch, kind, action_name, change, admin):
    from appointment_bot.database_models import Client
    from appointment_bot.repositories import ClientRepository

    monkeypatch.setattr(settings, "NOTIFY_USER_ID", ADMIN)
    client, actor = 3006, ADMIN if admin else 3006
    with card_ui.db.get_session() as session, session.begin():
        ensure_profile(session, client)
    generation = goals.view(card_ui.db, client, client, kind=kind)[0]
    card = goals.save(card_ui.db, client, client, kind=kind, generation=generation, goal_id="d" * 32,
                      title="PRIVATE_OLD_TITLE", description="PRIVATE_OLD_DESCRIPTION")
    async with card_ui.application() as app:
        async def click(name):
            await app.send(data=button(app, f"therapy_{kind}:{name}:"), user_id=actor)

        if admin:
            await open_card(app)
            await app.send(data=button(app, f"admin_card:{kind}:"))
        else:
            await app.send(data=f"therapy_{kind}:open", user_id=actor)
        if action_name != "edit":
            await click("edit")
        if change in ("profile", "recreated_profile"):
            with card_ui.db.get_session() as session:
                assert ClientRepository(session).delete_all_user_data(client)
                if change == "recreated_profile":
                    ClientRepository(session).save(Client(chat_id=client, name="New synthetic profile"))
            if change == "recreated_profile":
                fresh = goals.view(card_ui.db, client, client, kind=kind)[0]
                assert fresh != generation
                goals.save(card_ui.db, client, client, kind=kind, generation=fresh, goal_id=card.goal_id,
                           title="PRIVATE_NEW_TITLE", description="PRIVATE_NEW_DESCRIPTION")
        elif change == "card":
            goals.remove(card_ui.db, client, client, kind=kind, generation=generation,
                         goal_id=card.goal_id, version=card.version)
        else:
            goals.save(card_ui.db, client, client, kind=kind, generation=generation, goal_id=card.goal_id,
                       version=card.version, title="PRIVATE_NEW_TITLE", description="PRIVATE_NEW_DESCRIPTION")
        if action_name == "text_edit":
            await app.send("Открыть редактор ещё раз", user_id=actor)
        else:
            await click(action_name)
        assert "PRIVATE" not in latest_output(app)["text"]
        data = app.app.user_data[actor][c.UD_THERAPY_GOALS]
        assert data["stage"] == "error" and "goal" not in data and "draft" not in data
        # There is no stale edit/delete button or replacement card confirmation.
        assert data["actions"] == {"view", "exit"}
        if change != "profile":
            found = goals.view(card_ui.db, client, client, kind=kind)[2]
            assert [item.description for item in found] == ([] if change == "card" else ["PRIVATE_NEW_DESCRIPTION"])


def category_action(app, kind, name):
    return next(item["callback_data"] for row in app.output["reply_markup"]["inline_keyboard"] for item in row
                if item.get("callback_data", "").startswith(f"therapy_{kind}:{name}:"))


def seed_cards(db, kind, count):
    generation, _, _ = goals.view(db, CLIENT, CLIENT, kind=kind)
    for index in range(count):
        goals.save(db, CLIENT, CLIENT, generation=generation, kind=kind, goal_id=f"{index + 1:032x}",
                   title=f"Карточка {index + 1}", description=f"Описание {index + 1}")
    return generation


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
async def test_compact_card_and_returns_keep_selected_identity_after_other_removal(goal_ui, kind):
    generation = seed_cards(goal_ui.db, kind, 3)
    async with goal_ui.application() as app:
        async def click(name):
            await app.send(data=category_action(app, kind, name))
        await app.send(data=f"therapy_{kind}:open")
        rows = app.output["reply_markup"]["inline_keyboard"]
        assert [[b["callback_data"].split(":")[1] for b in row] for row in rows] == [
            ["list", "next"], ["edit", "add"], ["settings"], ["exit"]]
        await click("next")
        assert "Карточка 2" in app.output["text"]
        await click("settings")
        first = goals.view(goal_ui.db, CLIENT, CLIENT, kind=kind)[2][0]
        goals.remove(goal_ui.db, CLIENT, CLIENT, generation=generation, kind=kind,
                     goal_id=first.goal_id, version=first.version)
        await click("pref_back")
        assert "Карточка 2" in app.output["text"]
        await click("edit")
        await click("description")
        assert "Сейчас:\nОписание 2" in app.output["text"]
        await click("view")
        assert "Карточка 2" in app.output["text"]
        await click("add")
        await app.send("Несохранённый черновик")
        assert "Несохранённый черновик" in app.output["text"]
        await click("view")
        assert "Карточка 2" in app.output["text"]
        await click("next")
        assert "Карточка 3" in app.output["text"]
        assert len(goals.view(goal_ui.db, CLIENT, CLIENT, kind=kind)[2]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
async def test_named_picker_paginates_and_binds_to_card_id_not_position(goal_ui, kind):
    generation = seed_cards(goal_ui.db, kind, 8)
    async with goal_ui.application() as app:
        async def click(name):
            await app.send(data=category_action(app, kind, name))
        await app.send(data=f"therapy_{kind}:open")
        await click("list")
        rows = app.output["reply_markup"]["inline_keyboard"]
        assert [row[0]["text"] for row in rows[:6]] == [f"{i}. Карточка {i}" for i in range(1, 7)]
        assert "Страница 1 из 2" in app.output["text"]
        await click("list_next")
        assert "Страница 2 из 2" in app.output["text"]
        select = category_action(app, kind, "pick_7")
        first = goals.view(goal_ui.db, CLIENT, CLIENT, kind=kind)[2][0]
        goals.remove(goal_ui.db, CLIENT, CLIENT, generation=generation, kind=kind,
                     goal_id=first.goal_id, version=first.version)
        await app.send(data=select, user_id=OTHER)
        await app.send(data=select.replace("pick_7", "pick_999"))
        assert app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["stage"] == "list"
        await app.send(data=select)
        assert "Карточка 8" in app.output["text"]
        await click("previous")
        await app.send(data=select)
        assert "Карточка 7" in app.output["text"]  # consumed picker cannot reopen another card
        await click("list")
        assert "Страница 1 из 2" in app.output["text"]
        await click("view")
        assert "Карточка 7" in app.output["text"]


@pytest.mark.asyncio
async def test_picker_deleted_target_shows_notice_without_substituting_editable_card(goal_ui):
    generation = seed_cards(goal_ui.db, "practices", 2)
    async with goal_ui.application() as app:
        await app.send(data="therapy_practices:open")
        await app.send(data=category_action(app, "practices", "list"))
        select = category_action(app, "practices", "pick_1")
        target = goals.view(goal_ui.db, CLIENT, CLIENT, kind="practices")[2][1]
        goals.remove(goal_ui.db, CLIENT, CLIENT, kind="practices", generation=generation,
                     goal_id=target.goal_id, version=target.version)
        await app.send(data=select)
        assert "Эта карточка уже удалена" in app.output["text"]
        assert app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["stage"] == "list"
        assert "therapy_practices:edit:" not in str(app.output)
        assert "Карточка 2" not in str(app.output)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
async def test_reminder_compact_rows_presets_are_drafts_and_reject_forgery(goal_ui, kind):
    async with goal_ui.application() as app:
        async def click(name):
            await app.send(data=category_action(app, kind, name))
        await app.send(data=f"therapy_{kind}:preferences")
        await click("schedule")
        rows = app.output["reply_markup"]["inline_keyboard"]
        assert [len(row) for row in rows] == [4, 3, 3, 1, 1]
        assert [b["text"] for b in rows[2]] == ["✓ 11:00", "15:00", "19:00"]
        forged = category_action(app, kind, "time_1140").replace("time_1140", "time_1439")
        await app.send(data=forged)
        assert app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["draft"]["minute"] == 660
        await click("time_1140")
        await click("day_6")
        assert "Время: 19:00" in app.output["text"]
        assert goal_reminders.read_preference(goal_ui.db, CLIENT, kind=kind)["mask"] == 0
        await click("settings")  # Back discards, does not silently opt in.
        await click("schedule")
        assert "Время: 11:00" in app.output["text"]
        await click("day_0")
        await click("time_900")
        await app.send("19:35")
        assert not any(b["text"].startswith("✓") for b in app.output["reply_markup"]["inline_keyboard"][2])
        await click("save_schedule")
        pref = goal_reminders.read_preference(goal_ui.db, CLIENT, kind=kind)
        assert (pref["mask"], pref["minute"]) == (1, 1175)
        other = "practices" if kind == "goals" else "goals"
        assert goal_reminders.read_preference(goal_ui.db, CLIENT, kind=other)["mask"] == 0


@pytest.mark.asyncio
async def test_empty_and_full_sections_have_only_valid_actions(goal_ui):
    async with goal_ui.application() as app:
        await app.send(texts.THERAPY_GOALS_TEXT)
        actions = app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["actions"]
        assert actions == {"add", "settings", "exit"}
        seed_cards(goal_ui.db, "goals", 20)
        await app.send(texts.THERAPY_GOALS_TEXT)
        actions = app.app.user_data[CLIENT][c.UD_THERAPY_GOALS]["actions"]
        assert "add" not in actions and "list" in actions and "edit" in actions
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "description"))
        await app.send("🟢" * 1250)
        await app.send(data=action(app, "edit"))
        await app.send(data=action(app, "description"))
        assert len(app.output["text"].encode("utf-16-le")) // 2 < 4096
        assert app.output["protect_content"] and app.output.get("parse_mode") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goals", "practices"])
async def test_card_creation_date_only_moscow_boundary_edit_and_reopen(goal_ui, monkeypatch, kind):
    from appointment_bot.client_timezones import set_timezone
    now = [int(dt.datetime(2026, 9, 27, 22, 45, tzinfo=dt.timezone.utc).timestamp())]
    monkeypatch.setattr(goals, "time", SimpleNamespace(time=lambda: now[0]))
    set_timezone(goal_ui.db, CLIENT, "America/New_York")
    seed_cards(goal_ui.db, kind, 1)
    async with goal_ui.application() as app:
        await app.send(data=f"therapy_{kind}:open")
        assert app.output["text"].split("Дата добавления: ")[1].splitlines()[0] == "28.09.2026"
        now[0] += 3 * 86400
        await app.send(data=category_action(app, kind, "edit"))
        await app.send(data=category_action(app, kind, "title"))
        await app.send("Уточнённое название")
        assert app.output["text"].split("Дата добавления: ")[1].splitlines()[0] == "28.09.2026"
    async with goal_ui.application() as app:
        await app.send(data=f"therapy_{kind}:open")
        assert "Уточнённое название" in app.output["text"]
        assert app.output["text"].split("Дата добавления: ")[1].splitlines()[0] == "28.09.2026"
