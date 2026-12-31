"""Права, подтверждения и реальная маршрутизация общего Telegram-диалога без сети."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update

from appointment_bot import bot_keyboards, texts, therapist_schedule as schedule
from appointment_bot.broadcast_models import BroadcastProgress, BROADCAST_RUNNING, BROADCAST_CANCELLED
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.handlers import admin_panel_handlers as panel, admin_handlers, admin_week_handlers, constants as c
from appointment_bot.handlers import admin_digest_handlers, admin_target_broadcast_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler


def scenario(text="/admin", *, admin=True, chat_type="private", callback=None):
    user_id = settings.ADMIN_IDS[0] if admin else max(settings.ADMIN_IDS) + 1
    message = SimpleNamespace(text=text, message_id=50, has_protected_content=True,
                              reply_text=AsyncMock(return_value=SimpleNamespace(message_id=50)))
    query = SimpleNamespace(data=callback, message=message, answer=AsyncMock(),
                            edit_message_text=AsyncMock()) if callback else None
    update = SimpleNamespace(
        message=None if query else message, effective_message=message, callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=user_id if chat_type == "private" else -123, type=chat_type),
    )
    progress = BroadcastProgress(7, BROADCAST_RUNNING, 10, 3, 0, 7)
    service = SimpleNamespace(
        get_progress=Mock(return_value=progress),
        cancel=Mock(return_value=BroadcastProgress(7, BROADCAST_CANCELLED, 10, 3, 0, 7)),
        create=Mock(), run=AsyncMock(),
    )
    bot_data = {"broadcast_service": service}
    context = SimpleNamespace(user_data={}, args=[], bot_data=bot_data,
                              application=SimpleNamespace(bot_data=bot_data, stop_running=Mock()))
    return update, context, service


def labels(markup):
    return [button.text for row in markup.keyboard for button in row]


def _synthetic_day(day, rows):
    events = []
    for index, (hour, summary) in enumerate(rows):
        beginning = schedule.midnight(day) + timedelta(hours=hour)
        events.append({"id": f"synthetic-{index}", "summary": summary,
                       "start": {"dateTime": beginning.isoformat()},
                       "end": {"dateTime": (beginning + timedelta(hours=1)).isoformat()}})
    return schedule.summarize_week(events, schedule.monday_for(day)).days[day.weekday()]


def test_admin_entry_is_only_shown_to_admin_private_chat():
    assert texts.ADMIN_MENU_TEXT in labels(bot_keyboards.main_menu_keyboard(settings.ADMIN_IDS[0]))
    for chat_id in (None, -1001, max(settings.ADMIN_IDS) + 1):
        assert texts.ADMIN_MENU_TEXT not in labels(bot_keyboards.main_menu_keyboard(chat_id))


@pytest.mark.asyncio
async def test_open_panel_resets_all_pending_actions_but_keeps_profile():
    update, context, _ = scenario()
    context.user_data.update({c.UD_NAME: "Имя", "broadcast_message": "Черновик",
                              c.UD_ADMIN_ACTION: {}, c.UD_ADMIN_CLIENT_DELETE: {}, c.UD_BOOKING_CONFIRM_TOKEN: "token"})
    assert await panel.dispatch(update, context) == State.ADMIN_PANEL
    assert context.user_data == {c.UD_NAME: "Имя"}
    assert set(labels(update.message.reply_text.await_args.kwargs["reply_markup"])) == {
        item for row in panel.MENU_ROWS for item in row
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/admin", *panel.MENU_TEXTS, "/clients", "/broadcast", "/terminate"])
@pytest.mark.parametrize("admin,chat_type", [(False, "private"), (True, "supergroup")])
async def test_no_admin_action_is_available_outside_authorized_private_chat(text, admin, chat_type):
    update, context, service = scenario(text, admin=admin, chat_type=chat_type)
    assert await panel.dispatch(update, context) is None
    service.create.assert_not_called()
    service.cancel.assert_not_called()
    service.get_progress.assert_not_called()
    context.application.stop_running.assert_not_called()
    assert "reply_markup" not in update.message.reply_text.await_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("text,command", [(panel.CLIENTS, "list_clients"), (panel.HEALTH, "health_status"),
                                         (panel.HELP, "admin_command_help")])
async def test_panel_reuses_existing_handlers(text, command, mocker):
    update, context, _ = scenario(text)
    module = panel.admin_clients_handlers if text == panel.CLIENTS else admin_handlers
    action = mocker.patch.object(module, command, new_callable=AsyncMock)
    context.args = ["99"]
    assert await panel.dispatch(update, context) == State.ADMIN_PANEL
    assert context.args == []
    action.assert_awaited_once_with(update, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,manage", [(panel.CLIENTS, False), (panel.MANAGE_CLIENTS, True),
                                         (panel.LEGACY_CLIENTS, False), ("/clients", False)])
async def test_clients_panel_dispatches_view_and_management_separately(text, manage, mocker):
    update, context, _ = scenario(text)
    action = mocker.patch.object(panel.admin_clients_handlers, "list_clients", new_callable=AsyncMock)
    assert await panel.dispatch(update, context) == State.ADMIN_PANEL
    action.assert_awaited_once_with(update, context, **({"manage": True} if manage else {}))
    assert context.user_data[c.UD_ADMIN_SECTION] == "clients"


@pytest.mark.asyncio
@pytest.mark.parametrize("old_label,module,method,section", [
    ("🔔 Уведомления терапевта", admin_digest_handlers, "show_settings", "schedule"),
    ("📣 Создать рассылку", admin_handlers, "start_broadcast", "broadcast"),
    ("📅 Клиентам по датам", admin_target_broadcast_handlers, "start", "broadcast"),
])
async def test_renamed_admin_buttons_keep_their_saved_routes(old_label, module, method, section, mocker):
    action = mocker.patch.object(module, method, new_callable=AsyncMock, return_value=State.ADMIN_PANEL)
    conversation = build_conversation_handler()
    bot = SimpleNamespace(username="unit_test_bot")
    user_id = settings.ADMIN_IDS[0]
    for label in (old_label, panel.LEGACY_MENU_TEXT_ROUTES[old_label]):
        routed_update = Update.de_json({"update_id": 1, "message": {
            "message_id": 1, "date": 1, "text": label,
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "chat": {"id": user_id, "type": "private"},
        }}, bot)
        assert conversation.check_update(routed_update)[2].callback is panel.dispatch
        update, context, _ = scenario(label)
        assert await panel.dispatch(update, context) is State.ADMIN_PANEL
        assert context.user_data[c.UD_ADMIN_SECTION] == section
        assert action.await_args.args == (update, context)
    assert action.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("text,days", [(panel.TODAY, 0), (panel.TOMORROW, 1)])
async def test_day_buttons_use_configured_timezone(text, days, mocker):
    update, context, _ = scenario(text)
    send = mocker.patch.object(admin_handlers, "send_day_appointments", new_callable=AsyncMock)
    await panel.dispatch(update, context)
    assert send.await_args.args[2] == datetime.now(DEFAULT_TIMEZONE).date() + timedelta(days=days)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,valid", [("25.09", True), ("29-02-2028", True),
                                      ("31.02.2026", False), ("мусор", False)])
async def test_custom_date(text, valid, mocker):
    update, context, _ = scenario(text)
    send = mocker.patch.object(admin_handlers, "send_day_appointments", new_callable=AsyncMock)
    state = await panel.receive_date(update, context)
    assert state == (State.ADMIN_PANEL if valid else State.ADMIN_VIEW_DATE)
    assert send.await_count == int(valid)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [panel.TODAY, panel.TOMORROW, "/view_day 25-09-2030", "25.09.2030"])
async def test_schedule_routes_display_alter_as_plain_text_and_keep_schedule_menu(text, mocker):
    update, context, _ = scenario(text)
    if text.startswith("/"):
        context.args = text.split()[1:]  # Аргументы заполняет Telegram CommandHandler.
    name = "Тест <b>Имя</b> & Фамилия"
    read = mocker.patch.object(schedule, "load_day", new_callable=AsyncMock,
        side_effect=lambda day: _synthetic_day(day, [
            (10, "Клиент записан (Клиент бота)"),
            (14, f"🧩 Alter: {name} (test_user) (онлайн, индивидуально)"),
        ]))

    handler = panel.receive_date if text == "25.09.2030" else panel.dispatch
    assert await handler(update, context) == State.ADMIN_PANEL

    read.assert_awaited_once()
    if "2030" in text:
        assert read.await_args.args[0] == datetime(2030, 9, 25).date()
    calls = [call for call in update.message.reply_text.await_args_list
             if getattr(call.kwargs.get("reply_markup"), "inline_keyboard", None)]
    assert len(calls) == 1
    buttons = [button for row in calls[0].kwargs["reply_markup"].inline_keyboard for button in row]
    assert any("10:00–11:00 · Клиент бота" == button.text for button in buttons)
    assert any(name in button.text and "[Alter]" in button.text for button in buttons)
    assert name not in calls[0].args[0]  # Client names are not repeated above the cards.
    assert calls[0].kwargs["parse_mode"] is None
    assert calls[0].kwargs["disable_web_page_preview"] is True
    assert calls[0].kwargs["protect_content"] is True
    assert all(button.callback_data.startswith("admin_week:") for button in buttons)
    assert c.UD_ADMIN_WEEK in context.user_data
    assert context.user_data[c.UD_ADMIN_SECTION] == "schedule"


@pytest.mark.asyncio
@pytest.mark.parametrize("access", ["non_admin", "group", "wrong_chat", "no_chat", "no_message"])
async def test_schedule_sender_rechecks_private_admin_access_before_calendar_read(access, mocker):
    update, context, _ = scenario(admin=access != "non_admin", chat_type="group" if access == "group" else "private")
    if access == "wrong_chat":
        update.effective_chat.id += 1
    elif access == "no_chat":
        update.effective_chat = None
    elif access == "no_message":
        update.message = None
    read = mocker.patch.object(schedule, "load_day", new_callable=AsyncMock)

    await admin_handlers.send_day_appointments(update, context, datetime(2030, 9, 25).date())

    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("titles", [
    [f"Alter: Клиент {index:03d} " + "😀" * 80 for index in range(50)],
    ["Alter: " + "😀<&>" * 2000],
])
async def test_schedule_paginates_every_event_with_bounded_long_title_buttons(titles, mocker):
    update, context, _ = scenario()
    read = mocker.patch.object(schedule, "load_day", new_callable=AsyncMock,
                              side_effect=lambda day: _synthetic_day(day, [(14, title) for title in titles]))

    await admin_handlers.send_day_appointments(update, context, datetime(2030, 9, 25).date())

    call = update.message.reply_text.await_args
    seen, pages = [], 0
    while True:
        pages += 1
        body = call.args[0]
        assert "25.09.2030" in body
        assert len(body.encode("utf-16-le")) // 2 <= 4096
        assert call.kwargs["parse_mode"] is None
        assert call.kwargs["disable_web_page_preview"] is True
        buttons = [button for row in call.kwargs["reply_markup"].inline_keyboard for button in row]
        assert all(len(button.callback_data.encode("utf-8")) <= 64 for button in buttons)
        event_buttons = [button for button in buttons if button.callback_data.startswith("admin_week:event_")]
        assert all(len(button.text.encode("utf-16-le")) // 2 < 200 for button in event_buttons)
        data = context.user_data[c.UD_ADMIN_WEEK]
        seen.extend(data["actions"][button.callback_data.split(":")[1]] for button in event_buttons)
        forward = next((button for button in buttons if button.text == "Позже ➡️"), None)
        if forward is None:
            break
        callback_update, _, _ = scenario(callback=forward.callback_data)
        await admin_week_handlers.week_callback(callback_update, context)
        call = callback_update.callback_query.edit_message_text.await_args
    assert pages == (len(titles) + admin_week_handlers.DAY_PAGE_SIZE - 1) // admin_week_handlers.DAY_PAGE_SIZE
    assert len(seen) == len(set(seen)) == len(titles)
    assert set(seen) == {f"synthetic-{index}" for index in range(len(titles))}
    assert read.await_count == pages


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [False, True])
async def test_schedule_distinguishes_empty_day_from_calendar_failure(unavailable, mocker):
    update, context, _ = scenario()
    day = datetime(2030, 9, 25).date()
    mocker.patch.object(schedule, "load_day", new_callable=AsyncMock,
                       return_value=_synthetic_day(day, []),
                       side_effect=CalendarServiceError("private synthetic failure") if unavailable else None)

    await admin_handlers.send_day_appointments(update, context, datetime(2030, 9, 25).date())

    update.message.reply_text.assert_awaited_once()
    rendered = update.message.reply_text.await_args
    assert rendered.kwargs["protect_content"] is True
    assert "private synthetic failure" not in rendered.args[0]
    assert ("не означает, что записей нет" in rendered.args[0]) is unavailable
    assert ("Нет клиентских встреч" in rendered.args[0]) is not unavailable
    actions = context.user_data[c.UD_ADMIN_WEEK]["actions"]
    assert ("retry" in actions) is unavailable
    assert "back" in actions


@pytest.mark.asyncio
async def test_broadcast_cancel_requires_fresh_confirmation_of_exact_id():
    update, context, service = scenario(panel.CANCEL_BROADCAST)
    assert await panel.dispatch(update, context) == State.ADMIN_CONFIRM_ACTION
    service.cancel.assert_not_called()
    token = context.user_data[c.UD_ADMIN_ACTION]["token"]
    service.get_progress.return_value = BroadcastProgress(8, BROADCAST_RUNNING, 10, 3, 0, 7)
    confirm, _, _ = scenario(callback=f"admin_action:confirm:{token}")
    assert await panel.confirm_action(confirm, context) == State.ADMIN_PANEL
    service.cancel.assert_called_once_with(7)
    await panel.confirm_action(confirm, context)
    service.cancel.assert_called_once_with(7)
    assert confirm.callback_query.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["expired", "new_menu", "forged", "other_admin", "cancel"])
async def test_old_or_cancelled_confirmation_never_changes_service(reason):
    update, context, service = scenario(panel.CANCEL_BROADCAST)
    await panel.dispatch(update, context)
    token = context.user_data[c.UD_ADMIN_ACTION]["token"]
    if reason == "expired":
        context.user_data[c.UD_ADMIN_ACTION]["expires"] = 0
    elif reason == "new_menu":
        await panel.open_panel(update, context)
    elif reason == "forged":
        token = "badbadbadbadbad0"
    elif reason == "other_admin":
        context.user_data = {}
    confirm, _, _ = scenario(callback=f"admin_action:{'cancel' if reason == 'cancel' else 'confirm'}:{token}")
    await panel.confirm_action(confirm, context)
    service.cancel.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("admin,chat_type", [(False, "private"), (True, "group")])
@pytest.mark.parametrize("callback", ["admin_action:confirm:0123456789abcdef", "admin_clients:page:0",
                                      "admin_access:page:0", "admin_panel:open", "admin_panel:clients"])
async def test_callback_access_rechecked(admin, chat_type, callback, mocker):
    update, context, service = scenario(admin=admin, chat_type=chat_type, callback=callback)
    read = mocker.patch.object(panel.admin_clients_handlers, "list_clients", new_callable=AsyncMock)
    handler = panel.confirm_action if callback.startswith("admin_action") else (
        panel.clients_callback if callback.startswith("admin_clients") else
        panel.access_callback if callback.startswith("admin_access") else panel.panel_callback)
    assert await handler(update, context) is None
    read.assert_not_awaited()
    service.cancel.assert_not_called()
    assert update.callback_query.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_stop_needs_confirmation_and_rechecks_configuration(mocker):
    update, context, _ = scenario("/terminate")
    mocker.patch.object(settings, "ALLOW_REMOTE_TERMINATE", False)
    assert await panel.dispatch(update, context) == State.ADMIN_PANEL
    assert c.UD_ADMIN_ACTION not in context.user_data
    mocker.patch.object(settings, "ALLOW_REMOTE_TERMINATE", True)
    assert await panel.dispatch(update, context) == State.ADMIN_CONFIRM_ACTION
    context.application.stop_running.assert_not_called()
    token = context.user_data[c.UD_ADMIN_ACTION]["token"]
    confirm, _, _ = scenario(callback=f"admin_action:confirm:{token}")
    mocker.patch.object(settings, "ALLOW_REMOTE_TERMINATE", False)
    await panel.confirm_action(confirm, context)
    context.application.stop_running.assert_not_called()
    mocker.patch.object(settings, "ALLOW_REMOTE_TERMINATE", True)
    await panel.dispatch(update, context)
    token = context.user_data[c.UD_ADMIN_ACTION]["token"]
    confirm, _, _ = scenario(callback=f"admin_action:confirm:{token}")
    await panel.confirm_action(confirm, context)
    await panel.confirm_action(confirm, context)
    context.application.stop_running.assert_called_once_with()


@pytest.mark.asyncio
async def test_broadcast_preview_has_send_and_cancel_buttons():
    update, context, service = scenario("Текст для клиентов")
    assert await panel.receive_broadcast(update, context) == State.AWAITING_BROADCAST_CONFIRMATION
    assert context.user_data["broadcast_message"] == "Текст для клиентов"
    assert panel.SEND in labels(update.message.reply_text.await_args.kwargs["reply_markup"])
    service.create.assert_not_called()


@pytest.mark.asyncio
async def test_broadcast_preview_rejects_too_long_message():
    update, context, service = scenario("а" * 4000)
    assert await panel.receive_broadcast(update, context) == State.AWAITING_BROADCAST_MESSAGE
    assert "broadcast_message" not in context.user_data
    service.create.assert_not_called()


@pytest.mark.asyncio
async def test_removed_admin_cannot_confirm_broadcast():
    update, context, service = scenario(panel.SEND, admin=False)
    context.user_data["broadcast_message"] = "Черновик"
    await panel.confirm_broadcast(update, context)
    service.create.assert_not_called()
    assert "broadcast_message" not in context.user_data


def real_update(bot, text=None, callback=None):
    user = {"id": settings.ADMIN_IDS[0], "is_bot": False, "first_name": "Admin"}
    message = {"message_id": 1, "date": 1, "chat": {"id": user["id"], "type": "private"}, "from": user}
    if callback:
        data = {"update_id": 1, "callback_query": {"id": "1", "from": user, "chat_instance": "1",
                                                 "message": message, "data": callback}}
    else:
        message["text"] = text
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        data = {"update_id": 1, "message": message}
    return Update.de_json(data, bot)


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_text", ["/admin", texts.ADMIN_MENU_TEXT, "/start", "/cancel", panel.MAIN,
                                      texts.CONTACT_MENU_TEXT, "/health", "/clients", panel.BACK_TO_MAILINGS,
                                      panel.CANCEL, panel.BACK, panel.CLIENT_BASE, panel.SCHEDULE,
                                      panel.MAILINGS, panel.SYSTEM])
async def test_actual_conversation_exits_broadcast_and_does_not_send_later_yes(exit_text, mocker):
    bot = SimpleNamespace(username="unit_test_bot", send_message=AsyncMock())
    _, context, service = scenario()
    context.bot = bot
    context.application.bot = bot
    context.user_data[c.UD_NAME] = "Admin"
    service.create.return_value = BroadcastProgress(11, "completed", 0, 0, 0, 0)
    mocker.patch.object(panel.admin_clients_handlers, "list_clients", new_callable=AsyncMock)
    conversation = build_conversation_handler()

    async def process(text):
        update = real_update(bot, text)
        check = conversation.check_update(update)
        assert check is not None
        await conversation.handle_update(update, context.application, check, context)

    await process("/broadcast")
    await process("Сообщение клиентам")
    assert context.user_data["broadcast_message"] == "Сообщение клиентам"
    await process(exit_text)
    assert "broadcast_message" not in context.user_data
    await process("да")
    service.create.assert_not_called()
    expected_states = (State.THERAPIST_CONTACT_MENU,) if exit_text == texts.CONTACT_MENU_TEXT else (
        State.ADMIN_PANEL, State.CHOOSING,
    )
    assert conversation._conversations[(settings.ADMIN_IDS[0], settings.ADMIN_IDS[0])] in expected_states


@pytest.mark.asyncio
async def test_actual_conversation_send_button_sends_once_then_returns_to_panel():
    bot = SimpleNamespace(username="unit_test_bot", send_message=AsyncMock())
    _, context, service = scenario()
    context.bot = context.application.bot = bot
    service.create.return_value = BroadcastProgress(11, "completed", 0, 0, 0, 0)
    conversation = build_conversation_handler()
    for text in (panel.BROADCAST, "Текст рассылки", panel.SEND, panel.SEND):
        update = real_update(bot, text)
        check = conversation.check_update(update)
        assert check is not None
        await conversation.handle_update(update, context.application, check, context)
    service.create.assert_called_once_with(settings.ADMIN_IDS[0], "Текст рассылки")
    assert conversation._conversations[(settings.ADMIN_IDS[0], settings.ADMIN_IDS[0])] == State.ADMIN_PANEL
    assert context.user_data[c.UD_ADMIN_SECTION] == "broadcast"
    assert labels(bot.send_message.await_args.kwargs["reply_markup"]) == labels(panel.panel_keyboard("broadcast"))


@pytest.mark.asyncio
@pytest.mark.parametrize("text,stop", [
    ("/terminate", True), (panel.STOP, True),
    ("/broadcast_cancel 7", False), (panel.CANCEL_BROADCAST, False),
])
async def test_actual_dangerous_commands_require_confirmation_and_execute_only_once(text, stop, mocker):
    mocker.patch.object(settings, "ALLOW_REMOTE_TERMINATE", True)
    bot = SimpleNamespace(
        username="unit_test_bot", send_message=AsyncMock(),
        answer_callback_query=AsyncMock(), edit_message_text=AsyncMock(),
    )
    _, context, service = scenario()
    context.bot = context.application.bot = bot
    conversation = build_conversation_handler()

    async def process(update):
        check = conversation.check_update(update)
        assert check is not None
        await conversation.handle_update(update, context.application, check, context)

    await process(real_update(bot, text))
    key = (settings.ADMIN_IDS[0], settings.ADMIN_IDS[0])
    assert conversation._conversations[key] == State.ADMIN_CONFIRM_ACTION
    service.cancel.assert_not_called()
    context.application.stop_running.assert_not_called()
    token = context.user_data[c.UD_ADMIN_ACTION]["token"]
    # Новая последняя рассылка не должна подменить подтверждаемый ID.
    service.get_progress.return_value = BroadcastProgress(8, BROADCAST_RUNNING, 10, 3, 0, 7)
    for _ in range(2):
        await process(real_update(bot, callback=f"admin_action:confirm:{token}"))

    assert conversation._conversations[key] == State.ADMIN_PANEL
    assert c.UD_ADMIN_ACTION not in context.user_data
    if stop:
        context.application.stop_running.assert_called_once_with()
        service.cancel.assert_not_called()
    else:
        service.cancel.assert_called_once_with(7)
        context.application.stop_running.assert_not_called()


def test_admin_entries_win_over_every_other_conversation_state_and_work_after_restart():
    bot = SimpleNamespace(username="unit_test_bot")
    conversation = build_conversation_handler()
    key = (settings.ADMIN_IDS[0], settings.ADMIN_IDS[0])
    for state in [None, *State]:
        conversation._conversations[key] = state
        for text in (*panel.MENU_TEXTS, *(f"/{command}" for command in panel.COMMANDS)):
            check = conversation.check_update(real_update(bot, text))
            assert check[2].callback is panel.dispatch
        for data, callback in (("admin_clients:page:0", panel.clients_callback),
                               ("admin_clients:manage:0", panel.clients_callback),
                               ("admin_access:page:0", panel.access_callback),
                               ("admin_action:confirm:0123456789abcdef", panel.confirm_action),
                               *((f"admin_panel:{section}", panel.panel_callback) for section in ("open", *panel.SECTIONS))):
            check = conversation.check_update(real_update(bot, callback=data))
            assert check[2].callback is callback


@pytest.mark.asyncio
@pytest.mark.parametrize("section,expected", [
    ("clients", [panel.CLIENTS, panel.SEARCH_CLIENTS, panel.MANAGE_CLIENTS, panel.BLOCKS, panel.ARCHIVE_CLIENTS, panel.BACK]),
    ("schedule", [panel.TODAY, panel.TOMORROW, panel.WEEK, panel.DATE,
                  panel.ABSENCES, panel.STATISTICS, panel.DIGESTS, panel.BACK]),
    ("broadcast", [panel.BROADCAST, panel.TARGET_BROADCAST, panel.STATUS, panel.CANCEL_BROADCAST, panel.BACK]),
    ("system", [panel.HEALTH, panel.NOTIFICATIONS, panel.HELP, panel.STOP, panel.BACK]),
])
async def test_sections_contain_only_their_tools_and_back_returns_to_root(section, expected):
    update, context, service = scenario(panel.SECTIONS[section][0])
    context.user_data.update({c.UD_NAME: "Admin", "broadcast_message": "Старый текст",
                              c.UD_ADMIN_ACTION: {}, c.UD_ADMIN_ACCESS: {}, c.UD_ADMIN_CLIENT_DELETE: {}})
    assert await panel.dispatch(update, context) == State.ADMIN_PANEL
    assert labels(update.message.reply_text.await_args.kwargs["reply_markup"]) == expected
    assert context.user_data == {c.UD_NAME: "Admin", c.UD_ADMIN_SECTION: section,
                                 c.UD_ADMIN_PARENT_MENU: section}
    service.create.assert_not_called()
    service.cancel.assert_not_called()
    context.application.stop_running.assert_not_called()
    update.message.text = panel.BACK
    await panel.dispatch(update, context)
    assert labels(update.message.reply_text.await_args.kwargs["reply_markup"]) == [
        panel.CLIENT_BASE, panel.SCHEDULE, panel.MAILINGS, panel.SYSTEM, panel.MAIN,
    ]
    assert c.UD_ADMIN_SECTION not in context.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_text", [panel.BACK_TO_SCHEDULE, panel.CANCEL, "/cancel"])
async def test_real_date_input_returns_to_schedule_without_reading_calendar(exit_text, mocker):
    bot = SimpleNamespace(username="unit_test_bot", send_message=AsyncMock())
    _, context, _ = scenario()
    context.bot = context.application.bot = bot
    send = mocker.patch.object(admin_handlers, "send_day_appointments", new_callable=AsyncMock)
    conversation = build_conversation_handler()
    for text in (panel.DATE, exit_text):
        update = real_update(bot, text)
        check = conversation.check_update(update)
        assert check is not None
        await conversation.handle_update(update, context.application, check, context)
    send.assert_not_awaited()
    assert context.user_data[c.UD_ADMIN_SECTION] == "schedule"
    assert labels(bot.send_message.await_args.kwargs["reply_markup"]) == labels(panel.panel_keyboard("schedule"))


@pytest.mark.asyncio
@pytest.mark.parametrize("section", ["clients", "schedule", "broadcast", "system"])
async def test_inline_section_navigation_invalidates_old_actions(section):
    update, context, service = scenario(callback=f"admin_panel:{section}")
    context.user_data.update({"broadcast_message": "Старый текст", c.UD_ADMIN_ACCESS: {},
                              c.UD_ADMIN_ACTION: {}, c.UD_ADMIN_CLIENT_DELETE: {}})
    assert await panel.panel_callback(update, context) == State.ADMIN_PANEL
    assert context.user_data == {c.UD_ADMIN_SECTION: section, c.UD_ADMIN_PARENT_MENU: section}
    assert labels(update.effective_message.reply_text.await_args.kwargs["reply_markup"]) == labels(panel.panel_keyboard(section))
    service.cancel.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["clients", "access"])
async def test_old_client_buttons_restore_workspace_without_destroying_confirmation(kind, mocker):
    update, context, _ = scenario(callback=f"admin_{kind}:confirm:0123456789abcdef")
    context.user_data.update({"broadcast_message": "Черновик", c.UD_ADMIN_ACTION: {"old": True},
                              c.UD_ADMIN_CLIENT_DELETE: {"token": "delete"}, c.UD_ADMIN_ACCESS: {"token": "access"}})
    module, name, callback = (
        (panel.admin_clients_handlers, "list_clients", panel.clients_callback) if kind == "clients" else
        (panel.admin_access_handlers, "manage_access", panel.access_callback)
    )
    async def check_pending(*args):
        assert context.user_data[c.UD_ADMIN_CLIENT_DELETE] == {"token": "delete"}
        assert context.user_data[c.UD_ADMIN_ACCESS] == {"token": "access"}
        assert "broadcast_message" not in context.user_data
        assert c.UD_ADMIN_ACTION not in context.user_data
        return State.ADMIN_PANEL
    action = mocker.patch.object(module, name, side_effect=check_pending)
    assert await callback(update, context) == State.ADMIN_PANEL
    action.assert_awaited_once_with(update, context)
    assert context.user_data[c.UD_ADMIN_SECTION] == "clients"
    assert labels(update.effective_message.reply_text.await_args.kwargs["reply_markup"]) == labels(panel.workspace_keyboard())


@pytest.mark.asyncio
@pytest.mark.parametrize("text,handler,section", [
    (panel.CLIENTS, "clients", "clients"), (panel.HEALTH, "health_status", "system"),
    (panel.STATUS, "broadcast_status", "broadcast"), (panel.TODAY, "send_day_appointments", "schedule"),
])
async def test_tool_open_does_not_resend_parent_description_or_all_parent_actions(text, handler, section, mocker):
    update, context, _ = scenario(text)
    context.user_data[c.UD_ADMIN_SECTION] = section
    context.user_data[c.UD_ADMIN_PARENT_MENU] = section
    if handler == "clients":
        mocker.patch.object(panel.admin_clients_handlers, "list_clients", new_callable=AsyncMock)
    else:
        mocker.patch.object(admin_handlers, handler, new_callable=AsyncMock)
    await panel.dispatch(update, context)
    sent = update.message.reply_text.await_args_list
    assert len(sent) == 1
    assert panel.SECTIONS[section][1] not in sent[0].args[0]
    expected = panel.workspace_keyboard() if handler in ("clients", "send_day_appointments") else panel.back_keyboard(section)
    assert sent[0].kwargs["reply_markup"] == expected
    assert c.UD_ADMIN_PARENT_MENU not in context.user_data


def test_text_input_has_one_back_and_broadcast_preview_has_one_exit():
    for section, back in panel.SECTION_BACKS.items():
        assert labels(panel.back_keyboard(section)) == [back]
    assert labels(panel.workspace_keyboard()) == [texts.ADMIN_MENU_TEXT]


@pytest.mark.asyncio
async def test_broadcast_preview_does_not_offer_multiple_equivalent_cancel_paths():
    update, context, _ = scenario("Synthetic broadcast")
    await panel.receive_broadcast(update, context)
    assert labels(update.message.reply_text.await_args.kwargs["reply_markup"]) == [panel.SEND, panel.BACK_TO_MAILINGS]
    assert panel.BACK_TO_MAILINGS in update.message.reply_text.await_args.args[0]
    assert panel.CANCEL not in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_return_to_section_succeeds_if_old_inline_message_cannot_be_edited():
    from telegram.error import BadRequest
    update, context, _ = scenario(callback="admin_panel:clients")
    update.callback_query.edit_message_text.side_effect = BadRequest("Synthetic old message")
    assert await panel.panel_callback(update, context) is State.ADMIN_PANEL
    assert labels(update.effective_message.reply_text.await_args.kwargs["reply_markup"]) == labels(panel.panel_keyboard("clients"))
