"""Manual timezone preferences through the real private offline conversation."""

from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import BadRequest

from appointment_bot import bot_keyboards as keyboards, texts
from appointment_bot.access_control import UserAccessRepository
from appointment_bot.client_timezones import TIMEZONE_PRESETS, TIMEZONE_PRESET_GROUPS, read_timezone
from appointment_bot.database_models import Client, MeetingHistoryProfile
from appointment_bot.handlers import constants as c, timezone_handlers as handlers
from appointment_bot.handlers.states import State
from test_session_link_dialogs import CLIENT, OTHER, link_ui  # noqa: F401


@pytest.fixture
def timezone_ui(link_ui):
    with link_ui.db.get_session() as session:
        for user in (CLIENT, OTHER):
            session.add(MeetingHistoryProfile(chat_id=user, legacy_import_allowed=0,
                                             created_at=1, generation=f"{user:032x}", revision=0))
        session.commit()
    return link_ui


def callback(app, suffix):
    return next(button["callback_data"]
                for row in app.output["reply_markup"]["inline_keyboard"] for button in row
                if button.get("callback_data", "").endswith(suffix))


async def preset_callback(app, zone):
    page = next(index for index, (_label, values) in enumerate(TIMEZONE_PRESET_GROUPS) if zone in values)
    if app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["page"] != page:
        await app.send(data=callback(app, f":page:{page}"))
    index = next(index for index, (_label, value) in enumerate(TIMEZONE_PRESETS) if value == zone)
    return callback(app, f":set:{index}")


def visible_presets(app):
    return [button for row in app.output["reply_markup"]["inline_keyboard"] for button in row
            if ":set:" in button.get("callback_data", "")]


def assert_visible_group(app, page):
    buttons = visible_presets(app)
    values = [TIMEZONE_PRESETS[int(button["callback_data"].rsplit(":", 1)[1])][1] for button in buttons]
    assert values == list(TIMEZONE_PRESET_GROUPS[page][1])
    assert app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["page"] == page


@pytest.fixture
def read_only_timezone_ui(timezone_ui, monkeypatch):
    writes = []
    save = Mock(side_effect=AssertionError("Read-only navigation must not save preferences"))
    monkeypatch.setattr(handlers, "set_timezone", save)

    def record_write(_connection, _cursor, statement, _parameters, _context, _executemany):
        operation = statement.lstrip().split(None, 1)[0].upper()
        if operation in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER"}:
            writes.append(operation)

    event.listen(timezone_ui.db.engine, "before_cursor_execute", record_write)
    try:
        yield timezone_ui
        save.assert_not_called()
        assert writes == []
    finally:
        event.remove(timezone_ui.db.engine, "before_cursor_execute", record_write)


@pytest.mark.asyncio
async def test_group_navigation_and_manual_back_preserve_page_without_database_writes(read_only_timezone_ui):
    async with read_only_timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        assert_visible_group(app, 0)
        assert "Санкт-Петербург" in app.output["text"] and "Казань" in app.output["text"]
        rows = app.output["reply_markup"]["inline_keyboard"]
        moscow = [row for row in rows if any(button["text"] == "Москва · СПб · Казань" for button in row)]
        assert len(moscow) == 1 and len(moscow[0]) == 1
        tokens = [app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"]]

        await app.send(data=callback(app, ":page:1"))
        assert_visible_group(app, 1)
        assert "Другие страны" in app.output["text"]
        preset_rows = [row for row in app.output["reply_markup"]["inline_keyboard"]
                       if any(":set:" in button["callback_data"] for button in row)]
        assert len(preset_rows) == 6 and all(len(row) == 2 for row in preset_rows)
        tokens.append(app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"])

        await app.send(data=callback(app, ":manual"))
        assert "Напишите" in app.output["text"]
        assert not visible_presets(app)
        assert app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["page"] == 1
        tokens.append(app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"])
        await app.send("UTC+99")
        assert "Не удалось распознать" in app.output["text"]
        assert app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["page"] == 1
        tokens.append(app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"])
        await app.send(data=callback(app, ":choose"))
        assert_visible_group(app, 1)
        tokens.append(app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"])
        await app.send(data=callback(app, ":page:0"))
        assert_visible_group(app, 0)
        tokens.append(app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"])
        assert len(tokens) == len(set(tokens))
        await app.send(data="client_tz:back")
        assert app.state is State.EDIT_INFO_MENU
        assert c.UD_CLIENT_TIMEZONE not in app.app.user_data[CLIENT]
        assert read_timezone(read_only_timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
@pytest.mark.parametrize("label,zone", TIMEZONE_PRESETS)
async def test_every_city_button_saves_the_zone_and_reopens_its_group(timezone_ui, label, zone):
    page = next(index for index, (_label, values) in enumerate(TIMEZONE_PRESET_GROUPS) if zone in values)
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        await app.send(data=await preset_callback(app, zone))
        assert f"✅ Сохранено: {label}." in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == zone
        assert read_timezone(timezone_ui.db, OTHER) == "Europe/Moscow"
        assert_visible_group(app, page)
    async with timezone_ui.application() as restarted:
        await restarted.send(texts.CLIENT_TIMEZONE_TEXT)
        assert f"Сейчас: {label}." in restarted.output["text"]
        assert_visible_group(restarted, page)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["UTC+05:30", "America/New_York", "PRIVATE_INVALID_ZONE"])
async def test_timezone_without_preset_opens_russian_group_without_changing_saved_value(timezone_ui, stored):
    with timezone_ui.db.get_session() as session:
        session.get(Client, CLIENT).timezone_name = stored
        session.commit()
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        assert_visible_group(app, 0)
    with timezone_ui.db.get_session() as session:
        assert session.get(Client, CLIENT).timezone_name == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("old_action", [":set:0", ":manual", ":page:1"])
async def test_group_switch_expires_every_previous_screen_callback(read_only_timezone_ui, old_action):
    async with read_only_timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        stale = callback(app, old_action)
        await app.send(data=callback(app, ":page:1"))
        assert_visible_group(app, 1)
        await app.send(data=stale)
        assert "устарела" in app.output["text"]
        assert read_timezone(read_only_timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
@pytest.mark.parametrize("page,hidden_zone", [(0, "Asia/Jerusalem"), (1, "Europe/Moscow")])
async def test_current_token_cannot_select_a_city_hidden_in_another_group(read_only_timezone_ui, page, hidden_zone):
    async with read_only_timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        if page:
            await app.send(data=callback(app, f":page:{page}"))
        assert_visible_group(app, page)
        view = app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]
        hidden_index = next(index for index, (_label, zone) in enumerate(TIMEZONE_PRESETS) if zone == hidden_zone)
        await app.send(data=f"client_tz:{view['token']}:set:{hidden_index}")
        assert "устарела" in app.output["text"]
        assert app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"] != view["token"]
        assert read_timezone(read_only_timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_page", ["-1", "2", "99", "100", "true", ""])
async def test_invalid_group_callback_is_read_only_and_recoverable(read_only_timezone_ui, invalid_page):
    async with read_only_timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        token = app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"]
        await app.send(data=f"client_tz:{token}:page:{invalid_page}")
        assert "устарела" in app.output["text"]
        assert_visible_group(app, 0)
        assert read_timezone(read_only_timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
async def test_profile_timezone_preset_roundtrip_and_fresh_settings(timezone_ui):
    async with timezone_ui.application() as app:
        await app.send(texts.PROFILE_MENU_TEXT)
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert "🌍 Ваш часовой пояс:" in app.output["text"]
        assert texts.CLIENT_TIMEZONE_TEXT in repr(app.reply_keyboard)
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        assert app.state is State.CLIENT_TIMEZONE
        assert app.reply_keyboard is None
        assert "Местоположение автоматически не определяется" in app.output["text"]
        assert "московскими" in app.output["text"]
        await app.send(data=await preset_callback(app, "Asia/Yekaterinburg"))
        assert "✅ Сохранено" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == "Asia/Yekaterinburg"
        assert read_timezone(timezone_ui.db, OTHER) == "Europe/Moscow"
        await app.send(data="client_tz:back")
        assert app.state is State.EDIT_INFO_MENU
        assert app.reply_keyboard == keyboards.info_menu_keyboard().to_dict()
        assert "Екатеринбург" in app.output["text"]
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.PROFILE_MENU


@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", [
    ("UTC+05:30", "UTC+05:30"), ("Europe/Berlin", "Europe/Berlin"), ("Москва", "Europe/Moscow"),
])
async def test_manual_timezone_accepts_only_explicit_input_and_persists_after_restart(timezone_ui, value, expected):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        await app.send(data=callback(app, ":manual"))
        assert "Напишите" in app.output["text"]
        await app.send(value)
        assert "✅ Сохранено" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == expected
    async with timezone_ui.application() as restarted:
        await restarted.send(texts.CLIENT_TIMEZONE_TEXT)
        assert "Сейчас:" in restarted.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["UTC+99", "Время как у меня в телефоне", " ", "до", "Asia/Not_A_City", "x" * 5000])
async def test_invalid_manual_value_has_help_and_never_changes_timezone(timezone_ui, value):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        await app.send(value)
        assert "Не удалось распознать" in app.output["text"]
        assert "UTC+05:30" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", ["preset", "manual"])
async def test_corrupt_saved_timezone_can_be_repaired_without_resetting_profile(timezone_ui, caplog, repair):
    private_value = "PRIVATE_INVALID_ZONE"
    with timezone_ui.db.get_session() as session:
        client = session.get(Client, CLIENT)
        client.timezone_name = private_value
        before = (client.name, client.telegram_contact, client.reminder_hours, client.second_reminder_hours)
        generation = session.get(MeetingHistoryProfile, CLIENT).generation
        session.commit()
    async with timezone_ui.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        assert "не распознан" in app.output["text"]
        assert "🔔 Напоминания" in app.output["text"]
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        assert app.state is State.CLIENT_TIMEZONE
        assert "Сохранённый часовой пояс не распознан" in app.output["text"]
        stale = await preset_callback(app, "Asia/Yekaterinburg")
        with timezone_ui.db.get_session() as session:
            assert session.get(Client, CLIENT).timezone_name == private_value
        if repair == "manual":
            await app.send(data=callback(app, ":manual"))
            await app.send("UTC+99")
            assert "Не удалось распознать" in app.output["text"]
            await app.send("Europe/Berlin")
            expected = "Europe/Berlin"
        else:
            await app.send(data=await preset_callback(app, "Europe/Moscow"))
            expected = "Europe/Moscow"
        assert "✅ Сохранено" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == expected
        await app.send(data=stale)
        assert "устарела" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == expected
        await app.send(data="client_tz:back")
        assert "не распознан" not in app.output["text"]
        assert private_value not in caplog.text + repr(app.request.calls)
    with timezone_ui.db.get_session() as session:
        client = session.get(Client, CLIENT)
        assert (client.name, client.telegram_contact, client.reminder_hours, client.second_reminder_hours) == before
        assert session.get(MeetingHistoryProfile, CLIENT).generation == generation


@pytest.mark.asyncio
async def test_timezone_repair_rejects_deleted_and_recreated_profile(timezone_ui):
    with timezone_ui.db.get_session() as session:
        session.get(Client, CLIENT).timezone_name = "UTC+99"
        session.commit()
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        stale = await preset_callback(app, "Europe/Moscow")
        with timezone_ui.db.get_session() as session:
            session.get(MeetingHistoryProfile, CLIENT).generation = "f" * 32
            session.commit()
        await app.send(data=stale)
        assert "Профиль изменился" in app.output["text"]
        with timezone_ui.db.get_session() as session:
            assert session.get(Client, CLIENT).timezone_name == "UTC+99"
        await app.send(data=await preset_callback(app, "Europe/Moscow"))
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
async def test_repeat_old_button_after_new_selection_cannot_overwrite_timezone(timezone_ui):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        stale = await preset_callback(app, "Europe/Moscow")
        await app.send(data=await preset_callback(app, "Asia/Yekaterinburg"))
        await app.send(data=stale)
        assert "устарела" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == "Asia/Yekaterinburg"


@pytest.mark.asyncio
async def test_restart_callback_recovers_without_applying_stale_selection(timezone_ui):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        stale = await preset_callback(app, "Asia/Yekaterinburg")
    async with timezone_ui.application() as restarted:
        await restarted.send(data=stale)
        assert restarted.state is State.CLIENT_TIMEZONE
        assert "устарела" in restarted.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["button", "manual"])
async def test_recreated_profile_rejects_old_form_and_does_not_recreate_missing_profile(timezone_ui, mode):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        selected = await preset_callback(app, "Asia/Yekaterinburg")
        with timezone_ui.db.get_session() as session:
            session.get(MeetingHistoryProfile, CLIENT).generation = "f" * 32
            session.commit()
        await app.send(None if mode == "button" else "UTC+6", data=selected if mode == "button" else None)
        assert "Профиль изменился" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"
        selected = await preset_callback(app, "Asia/Yekaterinburg")
        with timezone_ui.db.get_session() as session:
            session.delete(session.get(Client, CLIENT))
            session.commit()
        await app.send(data=selected)
        assert "Профиль пока не создан" in app.output["text"]
        with timezone_ui.db.get_session() as session:
            assert session.get(Client, CLIENT) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"chat_id": -123, "chat_type": "group"}, {"chat_id": OTHER}])
@pytest.mark.parametrize("callback_entry", [False, True])
async def test_private_guard_precedes_preferences_read(timezone_ui, monkeypatch, identity, callback_entry):
    read = Mock(side_effect=AssertionError("Must not read any client preferences"))
    monkeypatch.setattr(handlers, "read_timezone_snapshot", read)
    async with timezone_ui.application() as app:
        await app.send(None if callback_entry else texts.CLIENT_TIMEZONE_TEXT,
                       data="client_tz:deadbeef:set:1" if callback_entry else None, **identity)
        read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["read_timezone_snapshot", "set_timezone"])
async def test_database_failure_is_not_success_and_does_not_log_private_detail(timezone_ui, monkeypatch, caplog, broken):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        selected = await preset_callback(app, "Asia/Yekaterinburg")
        monkeypatch.setattr(handlers, broken, Mock(side_effect=SQLAlchemyError("PRIVATE_DIAGNOSTIC")))
        await app.send(data=selected if broken == "set_timezone" else callback(app, ":manual"))
        assert "Не удалось" in app.output["text"]
        assert "✅" not in app.output["text"]
        assert "PRIVATE_DIAGNOSTIC" not in caplog.text + repr(app.request.calls)
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
@pytest.mark.parametrize("destination,expected", [
    (texts.BACK_BUTTON_TEXT, State.EDIT_INFO_MENU),
    (texts.CANCEL_ACTION_TEXT, State.EDIT_INFO_MENU),
    (texts.PROFILE_MENU_TEXT, State.PROFILE_MENU),
    (texts.PROFILE_SETTINGS_TEXT, State.EDIT_INFO_MENU),
    (texts.BOOK_SESSION_TEXT, State.BOOKING_MENU),
    ("/start", State.CHOOSING),
])
async def test_global_navigation_is_not_interpreted_as_timezone(timezone_ui, destination, expected):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        await app.send(data=callback(app, ":manual"))
        await app.send(destination)
        assert app.state is expected
        assert c.UD_CLIENT_TIMEZONE not in app.app.user_data[CLIENT]
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
async def test_missing_profile_entry_is_read_only_and_back_works(timezone_ui):
    with timezone_ui.db.get_session() as session:
        session.delete(session.get(Client, CLIENT))
        session.commit()
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        assert "Профиль пока не создан" in app.output["text"]
        assert c.UD_CLIENT_TIMEZONE not in app.app.user_data[CLIENT]
        assert len(app.output["reply_markup"]["inline_keyboard"]) == 1
        await app.send(data="client_tz:back")
        assert app.state is State.EDIT_INFO_MENU
    with timezone_ui.db.get_session() as session:
        assert session.get(Client, CLIENT) is None


@pytest.mark.asyncio
async def test_uneditable_old_timezone_screen_falls_back_to_private_message(timezone_ui):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        original = app.request.do_request

        async def request(url, method, request_data=None, **kwargs):
            if url.rsplit("/", 1)[-1] == "editMessageText":
                raise BadRequest("Message to edit not found")
            return await original(url, method, request_data, **kwargs)

        app.request.do_request = request
        await app.send(data=callback(app, ":manual"))
        assert "Напишите" in app.output["text"]
        assert app.output["protect_content"] is True


@pytest.mark.asyncio
async def test_malformed_callback_never_applies_timezone(timezone_ui):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        token = app.app.user_data[CLIENT][c.UD_CLIENT_TIMEZONE]["token"]
        await app.send(data=f"client_tz:{token}:set:99")
        assert "устарела" in app.output["text"]
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
async def test_blocking_between_open_and_save_prevents_mutation(timezone_ui):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        selected = await preset_callback(app, "Asia/Yekaterinburg")
        with timezone_ui.db.get_session() as session:
            UserAccessRepository(session).set_blocked(CLIENT, True, expected=False, actor=1001)
        await app.send(data=selected)
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"


@pytest.mark.asyncio
async def test_edited_timezone_input_is_not_applied(timezone_ui):
    async with timezone_ui.application() as app:
        await app.send(texts.CLIENT_TIMEZONE_TEXT)
        await app.send("UTC+6", edited=True)
        assert read_timezone(timezone_ui.db, CLIENT) == "Europe/Moscow"
