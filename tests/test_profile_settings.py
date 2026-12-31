"""Fresh settings, minimal profile menus and local return paths, fully offline."""

import datetime as dt
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.exc import SQLAlchemyError
from telegram import CallbackQuery, Chat, InaccessibleMessage, Update, User
from telegram.error import BadRequest
from telegram.warnings import PTBUserWarning

from appointment_bot import bot_keyboards as keyboards, texts
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database_models import (
    Client, ClientSessionLink, GoalReminderPreference, MeetingHistoryProfile,
    PracticeReminderPreference, RecurringBooking, RecurringPause,
)
from appointment_bot.handlers import constants as c, profile_edit_handlers as handlers
from appointment_bot.handlers import profile_registration_handlers as registration
from appointment_bot.handlers import subscription_handlers
from appointment_bot.handlers.states import State
from appointment_bot.meeting_history import ensure_profile
from test_menu_scenarios import CLIENT_ID, menu_scene, visible_reply_keyboard  # noqa: F401
from test_session_link_dialogs import CLIENT, OTHER, URL, link_ui  # noqa: F401


def output(driver):
    return next(call["parameters"] for call in reversed(driver.request.calls)
                if call["method"] in {"sendMessage", "editMessageText"})


def labels(markup):
    return [button.text for row in markup.keyboard for button in row]


@contextmanager
def settings_queries(db):
    """Record query shape and result types, without parameters or private values."""
    queries = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        columns = getattr(getattr(context.compiled, "statement", None), "selected_columns", ())
        queries.append((statement, {column.key: column.type for column in columns}))

    sqlalchemy_event.listen(db.engine, "after_cursor_execute", capture)
    try:
        yield queries
    finally:
        sqlalchemy_event.remove(db.engine, "after_cursor_execute", capture)


@pytest.mark.parametrize("case", [
    "complete", "missing_link", "removed_link", "empty_link", "missing_rule", "missing_pause",
    "missing_all", "missing_client", "malformed",
])
def test_settings_snapshot_is_one_private_read_with_optional_relations(link_ui, case):
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    with link_ui.db.get_session() as session:
        rule = RecurringBooking(chat_id=CLIENT, day_of_week=0, time="10:00")
        session.add(rule)
        session.flush()
        pause = RecurringPause(chat_id=CLIENT, rule_id=rule.id, rule_day=0, rule_time="10:00",
                               from_on=today.isoformat(), resume_on=(today + dt.timedelta(days=7)).isoformat(),
                               operation="a" * 32, phase="complete", payload="private journal")
        session.add(pause)
        session.flush()
        if case in {"missing_link", "missing_all"}:
            session.delete(session.get(ClientSessionLink, CLIENT))
        elif case in {"removed_link", "empty_link"}:
            session.get(ClientSessionLink, CLIENT).url = None if case == "removed_link" else ""
        if case in {"missing_rule", "missing_all"}:
            session.delete(rule)
        if case in {"missing_pause", "missing_all"}:
            session.delete(pause)
        if case == "missing_client":
            session.delete(session.get(Client, CLIENT))
        elif case == "malformed":
            rule.day_of_week, pause.from_on = 9, "invalid"
            client = session.get(Client, CLIENT)
            client.timezone_name = "not-a-timezone"
            client.reminder_hours, client.second_reminder_hours, client.next_booking_hours = None, .25, None
        session.commit()

    with settings_queries(link_ui.db) as queries:
        result = handlers._settings_snapshot(link_ui.db, CLIENT)

    assert len(queries) == 1
    statement, columns = queries[0]
    assert statement.lstrip().upper().startswith("SELECT")
    assert not {"url", "session_key", "payload", "version", "updated_by", "updated_at", "title", "description",
                "next_booking_since"}.intersection(columns)
    assert columns["has_link"].python_type is bool
    assert "recurring_pauses.payload" not in statement
    assert URL not in repr(result) and "private journal" not in repr(result)
    if case == "missing_client":
        assert result is None  # Orphaned relations must not become a profile.
        return
    assert result["name"] == f"Synthetic client {CLIENT}"
    assert result["contact"] == "@synthetic"
    assert result["goal_reminders"] == result["practice_reminders"] == "выключены"
    assert result["has_link"] is (case not in {"missing_link", "removed_link", "empty_link", "missing_all"})
    if case == "malformed":
        assert "не удалось прочитать расписание" in result["schedule"]
        assert "Не удалось прочитать период паузы" in result["pause"]
        assert "не распознан" in result["timezone"]
        assert result["reminders"] == (None, .25)
        assert result["next_booking"] == "выключено"
    else:
        assert result["schedule"] == ("не настроена" if case in {"missing_rule", "missing_all"}
                                      else "Раз в неделю: Понедельник, 10:00")
        if case in {"missing_pause", "missing_all"}:
            assert result["pause"] is None
        else:
            assert "Пауза:" in result["pause"]


def test_main_and_profile_menus_have_one_place_for_each_setting():
    main = labels(keyboards.main_menu_keyboard(CLIENT))
    assert main.count(texts.PROFILE_MENU_TEXT) == 1
    assert not {texts.STATISTICS_TEXT, texts.SET_REMINDER_TEXT, texts.SESSION_LINK_TEXT}.intersection(main)
    assert labels(keyboards.profile_menu_keyboard()) == [
        texts.PROFILE_SETTINGS_TEXT, texts.STATISTICS_TEXT, texts.BACK_BUTTON_TEXT,
    ]
    settings = labels(keyboards.info_menu_keyboard())
    assert len(settings) == len(set(settings))
    assert texts.NEXT_BOOKING_REMINDER_TEXT not in settings
    assert settings.count(texts.SET_REMINDER_TEXT) == 1
    assert texts.EDIT_NAME_TEXT not in settings and texts.EDIT_CONTACT_TEXT not in settings
    assert settings.count(texts.MY_DATA_TEXT) == 1
    assert texts.PROFILE_SUBSCRIPTION_TEXT in settings
    # The old global booking entry must not consume the settings-origin button.
    assert texts.PROFILE_SUBSCRIPTION_TEXT not in texts.MAIN_MENU_OPTIONS_TEXTS
    assert texts.MANAGE_SUBSCRIPTION_TEXT not in settings


@pytest.fixture
def therapy_preferences(link_ui):
    with link_ui.db.get_session() as session, session.begin():
        for user in (CLIENT, OTHER):
            profile = ensure_profile(session, user)
            for model, mask, minute in ((GoalReminderPreference, 5, 675),
                                        (PracticeReminderPreference, 32, 1170)):
                session.add(model(chat_id=user, generation=profile.generation, version="b" * 32,
                                  weekdays_mask=mask, minute=minute, timezone_name="Europe/Moscow"))
    return link_ui


@pytest.mark.parametrize("case", ["enabled", "disabled", "stale_profile", "missing_profile", "invalid_timezone"])
def test_therapy_summary_is_a_single_read_of_own_current_preferences(therapy_preferences, case):
    ui = therapy_preferences
    with ui.db.get_session() as session, session.begin():
        session.get(Client, CLIENT).timezone_name = "Europe/Berlin"
        if case == "disabled":
            session.get(GoalReminderPreference, CLIENT).weekdays_mask = 0
        elif case == "stale_profile":
            session.get(GoalReminderPreference, CLIENT).generation = "c" * 32
        elif case == "missing_profile":
            session.delete(session.get(MeetingHistoryProfile, CLIENT))
        elif case == "invalid_timezone":
            session.get(Client, CLIENT).timezone_name = "not-a-timezone"
        # An unrelated client's preference must not contribute to the summary.
        session.get(PracticeReminderPreference, OTHER).minute = 3
    with settings_queries(ui.db) as queries:
        data = handlers._settings_snapshot(ui.db, CLIENT)
    assert len(queries) == 1 and queries[0][0].lstrip().upper().startswith("SELECT")
    assert not {"title", "description", "generation", "version"}.intersection(queries[0][1])
    assert "goal_reminder_preferences.timezone_name" not in queries[0][0]
    assert "practice_reminder_preferences.timezone_name" not in queries[0][0]
    assert "00:03" not in repr(data)
    if case in {"stale_profile", "missing_profile"}:
        assert data["goal_reminders"].startswith("не удалось прочитать настройку")
    elif case == "invalid_timezone":
        assert data["goal_reminders"] == "включены, но нужно заново выбрать часовой пояс"
    else:
        assert data["goal_reminders"] == ("выключены" if case == "disabled" else
                                         "включены — Пн, Ср, 11:15 (Берлин)")
    if case not in {"missing_profile", "invalid_timezone"}:
        assert data["practice_reminders"] == "включены — Сб, 19:30 (Берлин)"
    elif case == "missing_profile":
        assert data["practice_reminders"].startswith("не удалось прочитать настройку")
    else:
        assert "выбрать часовой пояс" in data["practice_reminders"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,label,other_label", [("goals", "🎯 О целях", "🌱 О практиках"),
                                                  ("practices", "🌱 О практиках", "🎯 О целях")])
async def test_settings_refresh_therapy_reminders_after_turning_one_off(therapy_preferences, kind, label, other_label):
    async with therapy_preferences.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert "🎯 О целях: включены — Пн, Ср, 11:15 (Москва)" in app.output["text"]
        assert "🌱 О практиках: включены — Сб, 19:30 (Москва)" in app.output["text"]
        await app.send(data=f"therapy_{kind}:preferences")
        off = next(item["callback_data"] for row in app.output["reply_markup"]["inline_keyboard"] for item in row
                   if item.get("callback_data", "").startswith(f"therapy_{kind}:off:"))
        await app.send(data=off)
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert f"{label}: выключены" in app.output["text"]
        assert f"{other_label}: включены" in app.output["text"]
        assert app.output["protect_content"] is True
        assert app.output.get("parse_mode") is None
        with therapy_preferences.db.get_session() as session:
            assert session.get(GoalReminderPreference, OTHER).weekdays_mask == 5
            assert session.get(PracticeReminderPreference, OTHER).weekdays_mask == 32
        therapy_preferences.forbidden.assert_not_awaited()


@pytest.mark.asyncio
async def test_profile_root_needs_no_registration_and_keeps_two_sections(link_ui):
    with link_ui.db.get_session() as session:
        session.delete(session.get(Client, CLIENT))
        session.commit()
    async with link_ui.application() as app:
        await app.send(texts.PROFILE_MENU_TEXT)
        assert app.state is State.PROFILE_MENU
        assert app.reply_keyboard == keyboards.profile_menu_keyboard().to_dict()
        assert "Введите имя" not in app.output["text"]
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        assert "Профиль пока не создан" in app.output["text"]
        assert "ссылка пока не добавлена" in app.output["text"]
        assert URL not in repr(app.request.calls)
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.PROFILE_MENU
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.CHOOSING


@pytest.mark.asyncio
async def test_settings_show_fresh_reminders_schedule_pause_and_link_availability_only(link_ui):
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    with link_ui.db.get_session() as session:
        client = session.get(Client, CLIENT)
        client.reminder_hours, client.second_reminder_hours = .25, None
        rule = RecurringBooking(chat_id=CLIENT, day_of_week=0, time="10:00", anchor_date="2026-09-14",
                                second_day_of_week=3, second_time="11:00")
        session.add(rule)
        session.flush()
        session.add(RecurringPause(chat_id=CLIENT, rule_id=rule.id, rule_day=0, rule_time="10:00",
                                   from_on=today.isoformat(), resume_on=(today + dt.timedelta(days=14)).isoformat(),
                                   operation="a" * 32, phase="complete", payload="private journal"))
        session.commit()
    async with link_ui.application() as app:
        app.app.user_data[CLIENT].update({c.UD_NAME: "Outdated name", c.UD_CLIENT_STATISTICS: {"private": "old"}})
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        text = app.output["text"]
        assert "Напоминание 1: за 15 мин. до встречи" in text and "Напоминание 2: выключено" in text
        assert "🎯 О целях: выключены" in text and "🌱 О практиках: выключены" in text
        assert "Два раза в неделю" in text and "10:00" in text and "11:00" in text
        assert "Пауза:" in text and "Возобновление" in text
        assert "ссылка добавлена" in text and "Outdated name" not in text
        assert app.output["protect_content"] is True and app.output.get("parse_mode") is None
        assert URL not in repr(app.request.calls) and "private journal" not in repr(app.request.calls)
        assert c.UD_CLIENT_STATISTICS not in app.app.user_data[CLIENT]
        assert app.app.user_data[CLIENT][c.UD_NAME] == f"Synthetic client {CLIENT}"
        link_ui.replace(None)
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert "ссылка пока не добавлена" in app.output["text"]
        link_ui.service.get_for_client.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"chat_type": "group", "chat_id": -100}, {"chat_id": OTHER}])
async def test_settings_reject_cross_chat_reads_before_database(link_ui, monkeypatch, identity):
    read = Mock(side_effect=AssertionError("must reject before reading settings"))
    monkeypatch.setattr(handlers, "_settings_snapshot", read)
    async with link_ui.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT, **identity)
        read.assert_not_called()
        assert URL not in repr(app.request.calls)


@pytest.mark.asyncio
async def test_settings_database_failure_is_not_rendered_as_empty_settings(link_ui, monkeypatch, caplog):
    monkeypatch.setattr(handlers, "_settings_snapshot", Mock(side_effect=SQLAlchemyError("private=" + URL)))
    async with link_ui.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        assert handlers.SETTINGS_UNAVAILABLE in app.output["text"]
        assert "Профиль пока не создан" not in app.output["text"]
        assert URL not in caplog.text
        assert URL not in repr(app.request.calls)


@pytest.mark.asyncio
async def test_reminders_back_reopens_fresh_settings_and_invalidates_draft(menu_scene):
    async with menu_scene.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        await app.send(texts.SET_REMINDER_TEXT)
        assert app.state is State.SETTING_REMINDER
        token = app.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await app.click(f"reminder:{token}:open:session")
        token = app.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await app.click(f"reminder:{token}:open:1")
        assert app.state is State.SETTING_REMINDER
        token = app.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await app.click(f"reminder:{token}:back")
        assert app.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["section"] == "session"
        token = app.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await app.click(f"reminder:{token}:back")
        token = app.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await app.click(f"reminder:{token}:back")
        assert app.state is State.EDIT_INFO_MENU
        assert "Напоминание 1: за 12 ч. до встречи" in output(app)["text"]
        assert c.UD_REMINDER_SETTINGS not in app.app.user_data[CLIENT_ID]
        assert output(app)["reply_markup"] == keyboards.info_menu_keyboard().to_dict()
        menu_scene.listing.assert_not_awaited()


@pytest.mark.asyncio
async def test_regular_back_keeps_origin_settings_and_booking_paths_separate(menu_scene):
    async with menu_scene.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        await app.send(texts.PROFILE_SUBSCRIPTION_TEXT)
        assert app.state is State.MANAGE_SUBSCRIPTION
        assert app.app.user_data[CLIENT_ID][c.UD_SUBSCRIPTION_RETURN_TO] == "settings"
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        assert c.UD_SUBSCRIPTION_RETURN_TO not in app.app.user_data[CLIENT_ID]
        await app.send(texts.BOOK_SESSION_TEXT)
        await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.BOOKING_MENU
        menu_scene.listing.assert_not_awaited()


@pytest.mark.asyncio
async def test_regular_frequency_cancel_returns_to_settings(menu_scene):
    async with menu_scene.application() as app:
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        await app.send(texts.PROFILE_SUBSCRIPTION_TEXT)
        await app.send(texts.CREATE_SUBSCRIPTION_TEXT)
        assert app.state is State.CHOOSING_SUB_FREQUENCY
        assert app.app.user_data[CLIENT_ID][c.UD_SUBSCRIPTION_RETURN_TO] == "settings"
        await app.click("sub_frequency:cancel:")
        assert app.state is State.EDIT_INFO_MENU
        assert c.UD_SUBSCRIPTION_RETURN_TO not in app.app.user_data[CLIENT_ID]
        assert c.UD_SUBSCRIPTION_FREQUENCY_TOKEN not in app.app.user_data[CLIENT_ID]
        menu_scene.listing.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_method", ["callback", "text"])
async def test_pause_cancel_returns_to_settings_without_stale_origin(menu_scene, exit_method):
    async with menu_scene.application() as app:
        app.app.bot_data["scheduler_service"] = SimpleNamespace(pauses=SimpleNamespace(status=lambda _chat_id: None))
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        await app.send(texts.PROFILE_SUBSCRIPTION_TEXT)
        await app.send(texts.PAUSE_SUBSCRIPTION_TEXT)
        assert app.state is State.RECURRING_PAUSE_CONFIG
        assert visible_reply_keyboard(app.request) is None
        assert app.app.user_data[CLIENT_ID][c.UD_SUBSCRIPTION_RETURN_TO] == "settings"
        if exit_method == "callback":
            await app.click("recurring_pause:back")
        else:
            await app.send(texts.BACK_BUTTON_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        assert c.UD_SUBSCRIPTION_RETURN_TO not in app.app.user_data[CLIENT_ID]
        assert c.UD_PAUSE_DRAFT not in app.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
async def test_pause_status_uses_settings_controls_and_global_exit_clears_origin(menu_scene):
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    status = dict(from_on=today.isoformat(), resume_on=(today + dt.timedelta(days=7)).isoformat(),
                  cancelled=0, already_absent=0, remaining=0, review_count=0, is_active=True,
                  phase="complete", operation="a" * 32)
    async with menu_scene.application() as app:
        app.app.bot_data["scheduler_service"] = SimpleNamespace(pauses=SimpleNamespace(status=lambda _chat_id: status))
        await app.send(texts.PROFILE_SETTINGS_TEXT)
        await app.send(texts.PROFILE_SUBSCRIPTION_TEXT)
        await app.send(texts.PAUSE_SUBSCRIPTION_TEXT)
        assert app.state is State.EDIT_INFO_MENU
        assert visible_reply_keyboard(app.request) == keyboards.info_menu_keyboard().to_dict()["keyboard"]
        await app.send(texts.BOOK_SESSION_TEXT)
        # Leaving through any globally routed section must retire the parent.
        assert c.UD_SUBSCRIPTION_RETURN_TO not in app.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("name_edit", [True, False])
async def test_explicit_profile_edit_back_returns_to_my_data(link_ui, name_edit):
    message = SimpleNamespace(text=texts.BACK_BUTTON_TEXT, reply_text=AsyncMock())
    update = SimpleNamespace(message=message, effective_message=message, callback_query=None,
                             effective_chat=SimpleNamespace(id=CLIENT, type="private"),
                             effective_user=SimpleNamespace(id=CLIENT))
    context = SimpleNamespace(user_data={}, bot_data={"db": link_ui.db},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    pending = {c.PD_ACTION: c.ACTION_MANAGE_INFO,
               c.PD_EDITING_NAME_FLAG if name_edit else c.PD_EDITING_CONTACT_FLAG: True}
    context.user_data[c.UD_PENDING_DETAILS] = pending
    if name_edit:
        state = await registration._handle_name_special_inputs(update, context, message.text, CLIENT, pending)
    else:
        state = await registration._handle_tg_username_back_logic(update, context, pending)
    assert state is State.CLIENT_DATA
    assert c.UD_PENDING_DETAILS not in context.user_data
    assert context.bot.send_message.await_args.args[1].startswith(texts.MY_DATA_TEXT)
    assert context.user_data[c.UD_CLIENT_DATA]["actions"] == {"name", "contact", "therapy", "profile", "back"}


@pytest.mark.asyncio
@pytest.mark.parametrize("root", [False, True])
async def test_private_profile_recovers_after_callback_message_is_inaccessible(link_ui, root):
    update = SimpleNamespace(effective_message=None, callback_query=SimpleNamespace(), message=None,
                             effective_chat=SimpleNamespace(id=CLIENT, type="private"),
                             effective_user=SimpleNamespace(id=CLIENT))
    context = SimpleNamespace(user_data={c.UD_REMINDER_SETTINGS: {"token": "stale"}},
                              bot_data={"db": link_ui.db}, bot=SimpleNamespace(send_message=AsyncMock()))
    state = await (handlers._display_user_info_menu if root else handlers.show_settings)(update, context)
    assert state is (State.PROFILE_MENU if root else State.EDIT_INFO_MENU)
    assert c.UD_REMINDER_SETTINGS not in context.user_data
    sent = context.bot.send_message.await_args.kwargs
    assert sent["chat_id"] == CLIENT and sent["protect_content"] is True
    assert URL not in repr(sent)


@pytest.mark.asyncio
async def test_regular_name_back_keeps_saved_settings_parent(link_ui):
    message = SimpleNamespace(text=texts.BACK_BUTTON_TEXT, reply_text=AsyncMock())
    update = SimpleNamespace(message=message, effective_message=message, callback_query=None,
                             effective_chat=SimpleNamespace(id=CLIENT, type="private"),
                             effective_user=SimpleNamespace(id=CLIENT))
    pending = {c.PD_ACTION: c.ACTION_SUBSCRIPTION}
    context = SimpleNamespace(user_data={c.UD_SUBSCRIPTION_RETURN_TO: "settings", c.UD_PENDING_DETAILS: pending},
                              bot_data={"db": link_ui.db})
    assert await registration._handle_name_special_inputs(
        update, context, message.text, CLIENT, pending) is State.EDIT_INFO_MENU
    assert c.UD_SUBSCRIPTION_RETURN_TO not in context.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["settings", "booking"])
@pytest.mark.parametrize("failure", ["inaccessible", "deleted"])
async def test_regular_cancel_recovers_parent_when_inline_screen_is_unavailable(
        menu_scene, monkeypatch, origin, failure):
    async with menu_scene.application() as app:
        if origin == "settings":
            await app.send(texts.PROFILE_SETTINGS_TEXT)
            await app.send(texts.PROFILE_SUBSCRIPTION_TEXT)
        else:
            await app.send(texts.BOOK_SESSION_TEXT)
            await app.send(texts.MANAGE_SUBSCRIPTION_TEXT)
        await app.send(texts.CREATE_SUBSCRIPTION_TEXT)
        callback, message_id = app.button("sub_frequency:cancel:")
        assert app.state is State.CHOOSING_SUB_FREQUENCY
        first_fallback = len(app.request.calls)
        original_request = app.request.do_request
        failed_edits = []

        async def request(url, *args, **kwargs):
            if url.rsplit("/", 1)[-1] in {"editMessageText", "sendMessage"}:
                # Confirmation tokens and hidden drafts are retired before I/O.
                data = app.app.user_data[CLIENT_ID]
                assert c.UD_SUBSCRIPTION_FREQUENCY_TOKEN not in data
                assert c.UD_SUBSCRIPTION_RETURN_TO not in data
            if (failure == "deleted" and url.rsplit("/", 1)[-1] == "editMessageText"
                    and not failed_edits):
                failed_edits.append(True)
                raise BadRequest("Message to edit not found")
            return await original_request(url, *args, **kwargs)

        monkeypatch.setattr(app.request, "do_request", request)
        if failure == "inaccessible":
            # date=0 through Update.de_json can still yield Message in PTB;
            # use the real inaccessible type to exercise the local TypeError.
            message = InaccessibleMessage(chat=Chat(id=CLIENT_ID, type="private"), message_id=message_id)
            query = CallbackQuery(id="offline-inaccessible-cancel",
                                  from_user=User(id=CLIENT_ID, first_name="Synthetic", is_bot=False),
                                  chat_instance="offline", data=callback, message=message)
            query.set_bot(app.app.bot)
            update = Update(update_id=9000, callback_query=query)
            update.set_bot(app.app.bot)
            with pytest.warns(PTBUserWarning, match="InaccessibleMessage"):
                await app.app.process_update(update)
        else:
            await app.send(data=callback, message_id=message_id)
        assert not app.errors
        assert app.state is (State.EDIT_INFO_MENU if origin == "settings" else State.CHOOSING)
        assert output(app)["reply_markup"] == (
            keyboards.info_menu_keyboard() if origin == "settings" else keyboards.main_menu_keyboard(CLIENT_ID)
        ).to_dict()
        assert any(call["method"] == "sendMessage" and "Настройка отменена" in call["parameters"]["text"]
                   for call in app.request.calls[first_fallback:])
        assert bool(failed_edits) == (failure == "deleted")
        # The same inaccessible callback is routed to stale recovery after the
        # first cancellation. It too must be safe and cannot reuse the token.
        if failure == "inaccessible":
            with pytest.warns(PTBUserWarning, match="InaccessibleMessage"):
                await app.app.process_update(update)
        else:
            await app.send(data=callback, message_id=message_id)
        assert not app.errors
        app.assert_main_menu()
        menu_scene.listing.assert_not_awaited()
        menu_scene.gateway.assert_not_awaited()
        assert menu_scene.database_state() == menu_scene.before


@pytest.mark.asyncio
async def test_regular_exit_does_not_hide_unexpected_type_errors():
    query = SimpleNamespace(message=SimpleNamespace(is_accessible=True),
                            edit_message_text=AsyncMock(side_effect=TypeError("unexpected bug")))
    update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=CLIENT_ID))
    context = SimpleNamespace(user_data={c.UD_SUBSCRIPTION_RETURN_TO: "settings",
                                         c.UD_SUBSCRIPTION_FREQUENCY_TOKEN: "retire-before-io"},
                              bot=SimpleNamespace(send_message=AsyncMock()))
    with pytest.raises(TypeError, match="unexpected bug"):
        await subscription_handlers._finish_sub_flow(update, context, "Cancelled")
    assert not context.user_data
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["settings", "booking"])
async def test_regular_exit_with_missing_message_still_returns_to_parent(link_ui, origin):
    query = CallbackQuery(id="offline-missing-message", from_user=User(
        id=CLIENT, first_name="Synthetic", is_bot=False), chat_instance="offline")
    update = SimpleNamespace(callback_query=query, effective_message=None,
                             effective_chat=SimpleNamespace(id=CLIENT, type="private"),
                             effective_user=SimpleNamespace(id=CLIENT))
    context = SimpleNamespace(user_data={c.UD_SUBSCRIPTION_RETURN_TO: origin,
                                         c.UD_SUBSCRIPTION_FREQUENCY_TOKEN: "old-token"},
                              bot_data={"db": link_ui.db}, bot=SimpleNamespace(send_message=AsyncMock()))
    state = await subscription_handlers._finish_sub_flow(update, context, "Cancelled")
    assert state is (State.EDIT_INFO_MENU if origin == "settings" else State.CHOOSING)
    assert c.UD_SUBSCRIPTION_FREQUENCY_TOKEN not in context.user_data
    assert c.UD_SUBSCRIPTION_RETURN_TO not in context.user_data
    assert context.bot.send_message.await_count == 2
