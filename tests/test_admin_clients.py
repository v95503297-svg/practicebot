"""Права доступа и постраничный просмотр клиентской базы без её изменений."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler

from appointment_bot.config import settings
from appointment_bot.database import Client, ClientRepository
from appointment_bot.database_models import BlockedUser, ClientArchive
from appointment_bot.handlers import admin_clients_handlers as handlers
from appointment_bot.handlers import constants as c
from scenario_support import _clone_scenario_database


@pytest.fixture
def db(tmp_path, migrated_scenario_template):
    database = _clone_scenario_database(migrated_scenario_template, tmp_path / "admin-clients.sqlite3")
    try:
        yield database
    finally:
        database.engine.dispose()


def _add_clients(db, count=7, *, long_fields=False):
    session = db.get_session()
    try:
        # Обратный порядок вставки проверяет явную сортировку для стабильного листания.
        for index in range(count, 0, -1):
            ClientRepository(session).save(Client(
                chat_id=2000 + index,
                name=("😀" * 10000 if long_fields else f"Клиент {index}"),
                telegram_contact=("🦉" * 10000 if long_fields else f"@client_{index}"),
                reminder_hours=6 if index % 2 else None,
            ))
    finally:
        session.close()


def _scenario(*, user_id=None, chat_type="private", chat_id=None, callback=None, args=None):
    user_id = settings.ADMIN_IDS[0] if user_id is None else user_id
    chat_id = user_id if chat_id is None else chat_id
    message = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(
        data=callback, message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
    ) if callback is not None else None
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(type=chat_type, id=chat_id),
        message=None if query else message, callback_query=query,
    )
    return update, SimpleNamespace(args=args or [], user_data={}), message, query


def _card_buttons(output):
    return [button for row in output.kwargs["reply_markup"].inline_keyboard for button in row
            if button.callback_data.startswith("admin_card:open:")]


@contextmanager
def _selects(db):
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)


@pytest.mark.asyncio
async def test_clients_command_sends_first_page_with_private_delivery(db):
    _add_clients(db)
    update, context, message, _ = _scenario()
    with _selects(db) as statements:
        await handlers.list_clients(update, context, db=db)
    assert len(statements) == 3
    assert "blocked_users" in statements[-1]
    text = message.reply_text.await_args.args[0]
    assert "всего: 7" in text and "Страница 1 из 2" in text
    cards = _card_buttons(message.reply_text.await_args)
    assert [button.text for button in cards] == [f"👤 {index}. Клиент {index}" for index in range(1, 6)]
    assert all(word not in text for word in ("Клиент 1", "Telegram:", "ID:", "Напоминания:"))
    assert len(text) < 300
    kwargs = message.reply_text.await_args.kwargs
    assert kwargs["protect_content"] is True and kwargs["parse_mode"] is None
    assert kwargs["link_preview_options"].is_disabled is True
    assert any(button.callback_data == "admin_clients:page:1"
               for row in kwargs["reply_markup"].inline_keyboard for button in row)


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [None, "admin_clients:page:0", "admin_clients:manage:0", "admin_clients:close"])
async def test_non_admin_never_reads_client_database(callback):
    update, context, message, query = _scenario(user_id=max(settings.ADMIN_IDS) + 100, callback=callback)
    database = Mock()
    await handlers.list_clients(update, context, db=database)
    database.get_session.assert_not_called()
    if query:
        query.answer.assert_awaited_once_with("У вас нет прав для выполнения этой команды.", show_alert=True)
        query.edit_message_text.assert_not_awaited()
    else:
        assert "нет прав" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [None, "admin_clients:page:0", "admin_clients:manage:0"])
@pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel", "private"])
async def test_admin_cannot_publish_clients_to_group_or_other_chat(chat_type, callback):
    update, context, message, query = _scenario(chat_type=chat_type, chat_id=-123, callback=callback)
    database = Mock()
    await handlers.list_clients(update, context, db=database)
    database.get_session.assert_not_called()
    text = (query.answer if query else message.reply_text).await_args.args[0]
    assert "только в личном чате" in text
    if query:
        query.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_clients_page_argument_and_buttons_read_fresh_database(db):
    _add_clients(db)
    update, context, message, _ = _scenario(args=["2"])
    await handlers.list_clients(update, context, db=db)
    assert [button.text for button in _card_buttons(message.reply_text.await_args)] == [
        "👤 6. Клиент 6", "👤 7. Клиент 7",
    ]
    session = db.get_session()
    try:
        ClientRepository(session).delete_by_id(2006)
        ClientRepository(session).delete_by_id(2007)
    finally:
        session.close()
    update, context, _, query = _scenario(callback="admin_clients:page:1")
    await handlers.list_clients(update, context, db=db)
    text = query.edit_message_text.await_args.args[0]
    assert "всего: 5" in text and "Страница 1 из 1" in text
    assert [button.text for button in _card_buttons(query.edit_message_text.await_args)] == [
        f"👤 {index}. Клиент {index}" for index in range(1, 6)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [["0"], ["-1"], ["abc"], ["1", "2"], ["9" * 1000]])
async def test_invalid_page_arguments_do_not_query_database(args):
    update, context, message, _ = _scenario(args=args)
    database = Mock()
    await handlers.list_clients(update, context, db=database)
    database.get_session.assert_not_called()
    assert "Использование: /clients" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_empty_database_is_explicit_and_returns_to_client_section(db):
    update, context, message, _ = _scenario()
    with _selects(db) as statements:
        await handlers.list_clients(update, context, db=db)
    assert len(statements) == 1 and "count(" in statements[0].lower()
    assert "В активном списке пока нет клиентов" in message.reply_text.await_args.args[0]
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert [row[0].callback_data for row in buttons] == [
        "admin_panel:clients",
    ]


@pytest.mark.asyncio
async def test_read_only_view_links_to_details_but_has_no_destructive_buttons_or_tokens(db):
    _add_clients(db)
    update, context, message, _ = _scenario()
    handlers._load_page(db, 0, context, manage=True)
    context.user_data.update({c.UD_ADMIN_ACCESS: {"token": "old"}, c.UD_ADMIN_CLIENT_DELETE: {"token": "old"}})
    await handlers.list_clients(update, context, db=db)
    text = message.reply_text.await_args.args[0]
    assert "в карточке" in text
    assert all(word not in text for word in ("Клиент 1", "Telegram:", "ID:", "Напоминания:"))
    assert _card_buttons(message.reply_text.await_args)[0].text == "👤 1. Клиент 1"
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert not any(button.callback_data.startswith(("admin_clients:delete:", "admin_clients:purge:", "admin_access:"))
                   for row in buttons for button in row)
    assert not {c.UD_ADMIN_CLIENTS_VIEW, c.UD_ADMIN_CLIENT_DELETE, c.UD_ADMIN_ACCESS} & context.user_data.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("manage", [False, True])
async def test_full_list_only_has_local_actions_and_does_not_repeat_section_tools(db, manage):
    _add_clients(db)
    update, context, message, _ = _scenario()
    await handlers.list_clients(update, context, db=db, manage=manage)
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    data = [button.callback_data for row in buttons for button in row]
    assert not any(value.startswith("admin_book:pick:") for value in data)
    assert not {"admin_clients:search", "admin_clients:close"} & set(data)
    assert ("admin_clients:page:0" if manage else "admin_clients:manage:0") not in data
    assert ("admin_clients:manage:0" if manage else "admin_clients:page:0") not in data
    assert not any("Обновить" in button.text for row in buttons for button in row)
    assert data[-1] == "admin_panel:clients"
    assert len([value for value in data if value == "admin_panel:clients"]) == 1
    if not manage:
        card_rows = [row for row in buttons if row[0].callback_data.startswith("admin_card:open:")]
        assert len(card_rows) == 5 and all(len(row) == 1 for row in card_rows)
        assert set(context.user_data[c.UD_ADMIN_CLIENT_CARD_VIEW]["clients"]) == {
            str(2000 + number) for number in range(1, 6)
        }


@pytest.mark.asyncio
async def test_management_is_compact_and_each_name_is_next_to_its_own_access_button(db):
    _add_clients(db)
    update, context, message, _ = _scenario()
    await handlers.list_clients(update, context, db=db, manage=True)
    text = message.reply_text.await_args.args[0]
    assert "активных клиентов: 7" in text and "Страница 1 из 2" in text
    assert "Клиент 1" not in text and "Telegram:" not in text and "Напоминания:" not in text
    assert len(text) < 400
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    client_rows = [row for row in buttons if row[0].callback_data.startswith("admin_clients:delete:")]
    assert len(client_rows) == 5
    for index, row in enumerate(client_rows, 1):
        assert len(row) == 2
        assert row[0].text == f"🗑 {index}. Клиент {index}"
        assert row[0].callback_data.endswith(f":{2000 + index}")
        assert row[1].callback_data == f"admin_access:block:{2000 + index}"
    with db.get_session() as session:
        assert session.query(Client).count() == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["page", "manage"])
async def test_navigation_callback_encodes_mode_and_page_even_after_restart(db, route):
    _add_clients(db)
    update, context, _, query = _scenario(callback=f"admin_clients:{route}:1")
    # Явный маршрут кнопки важнее режима по умолчанию и не требует прежнего user_data.
    await handlers.list_clients(update, context, db=db, manage=route == "page")
    text = query.edit_message_text.await_args.args[0]
    buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    data = [button.callback_data for row in buttons for button in row]
    assert "Страница 2 из 2" in text
    assert f"admin_clients:{route}:0" in data and f"admin_clients:{route}:1" not in data
    assert any(value.startswith("admin_clients:delete:") for value in data) == (route == "manage")
    assert (c.UD_ADMIN_CLIENTS_VIEW in context.user_data) == (route == "manage")


@pytest.mark.asyncio
async def test_empty_management_view_has_no_delete_or_purge_buttons(db):
    update, context, message, _ = _scenario()
    with _selects(db) as statements:
        await handlers.list_clients(update, context, db=db, manage=True)
    assert len(statements) == 2 and "count(" in statements[0].lower()
    assert "LIMIT" in statements[1] and "blocked_users" not in statements[1]
    assert "В активном списке пока нет клиентов" in message.reply_text.await_args.args[0]
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert [row[0].callback_data for row in buttons] == [
        "admin_panel:clients",
    ]


@pytest.mark.asyncio
async def test_all_archived_profiles_still_allow_explicit_full_database_confirmation(db):
    _add_clients(db, count=2)
    with db.get_session() as session:
        session.add_all(ClientArchive(chat_id=chat_id, archived=1, version="a" * 32,
                                      updated_by=settings.ADMIN_IDS[0], updated_at=1)
                        for chat_id in (2001, 2002))
        session.commit()
    update, context, message, _ = _scenario()
    with _selects(db) as statements:
        await handlers.list_clients(update, context, db=db, manage=True)
    assert len(statements) == 2
    assert "активных клиентов: 0" in message.reply_text.await_args.args[0]
    buttons = [button for row in message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard for button in row]
    purge = next(button for button in buttons if button.callback_data.startswith("admin_clients:purge:"))
    assert purge.text == "⚠️ Удалить все профили"
    assert not any(button.callback_data.startswith(("admin_clients:delete:", "admin_access:")) for button in buttons)
    update, _, _, query = _scenario(callback=purge.callback_data)
    await handlers.list_clients(update, context, db=db)
    assert "(2)" in query.edit_message_text.await_args.args[0]
    assert "Включая активных клиентов и всех клиентов в архиве" in query.edit_message_text.await_args.args[0]
    assert not context.user_data[c.UD_ADMIN_CLIENT_DELETE]["ready"]
    with db.get_session() as session:
        assert session.query(Client).count() == 2 and session.query(ClientArchive).count() == 2


@pytest.mark.asyncio
async def test_management_names_are_bounded_and_plain_text(db):
    _add_clients(db, count=5, long_fields=True)
    update, context, message, _ = _scenario()
    await handlers.list_clients(update, context, db=db, manage=True)
    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    names = [row[0].text for row in buttons if row[0].callback_data.startswith("admin_clients:delete:")]
    assert len(names) == 5 and all(len(name) < 40 and name.endswith("…") for name in names)
    assert all(len(button.callback_data.encode()) <= 64 for row in buttons for button in row)


@pytest.mark.asyncio
async def test_database_error_is_not_reported_as_empty_and_session_is_closed():
    update, context, message, _ = _scenario()
    session = Mock()
    session.query.side_effect = SQLAlchemyError("database unavailable")
    database = Mock(get_session=Mock(return_value=session))
    await handlers.list_clients(update, context, db=database)
    assert "Не удалось прочитать базу" in message.reply_text.await_args.args[0]
    session.close.assert_called_once()


@pytest.mark.asyncio
async def test_close_hides_clients_without_touching_database():
    update, context, _, query = _scenario(callback="admin_clients:close")
    database = Mock()
    await handlers.list_clients(update, context, db=database)
    database.get_session.assert_not_called()
    assert query.edit_message_text.await_args.args[0] == "Список клиентов закрыт."
    assert query.edit_message_text.await_args.kwargs["reply_markup"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [
    "admin_clients:page:-1", "admin_clients:manage:1000000000",
    "admin_clients:delete:я" + "0" * 15 + ":2001", "admin_clients:unknown",
])
async def test_malformed_legacy_list_callbacks_do_not_read_or_change_data(callback):
    update, context, _, query = _scenario(callback=callback)
    database = Mock()
    await handlers.list_clients(update, context, db=database)
    database.get_session.assert_not_called()
    query.edit_message_text.assert_not_awaited()
    assert query.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_refresh_unchanged_page_is_not_an_error(db):
    update, context, _, query = _scenario(callback="admin_clients:page:0")
    query.edit_message_text.side_effect = BadRequest("Message is not modified")
    await handlers.list_clients(update, context, db=db)
    query.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_long_and_markup_like_client_fields_are_safe_plain_text(db):
    _add_clients(db, count=5, long_fields=True)
    update, context, message, _ = _scenario()
    await handlers.list_clients(update, context, db=db)
    text = message.reply_text.await_args.args[0]
    assert len(text.encode("utf-16-le")) // 2 < 4096
    names = [button.text for button in _card_buttons(message.reply_text.await_args)]
    assert len(names) == 5 and all(len(name) < 50 and name.endswith("…") for name in names)
    assert message.reply_text.await_args.kwargs["parse_mode"] is None
    assert handlers._short_field("<b>Анна</b>\nID: подмена", 80, "") == "<b>Анна</b> ID: подмена"


@pytest.mark.asyncio
async def test_compact_list_marks_blocked_clients_and_distinguishes_equal_names(db):
    _add_clients(db, count=2)
    with db.get_session() as session:
        session.get(Client, 2001).name = "Алексей Иванов"
        session.get(Client, 2002).name = "Алексей Иванов"
        session.add(BlockedUser(chat_id=2002, blocked_by=settings.ADMIN_IDS[0]))
        session.commit()
    update, context, message, _ = _scenario()
    await handlers.list_clients(update, context, db=db)
    cards = _card_buttons(message.reply_text.await_args)
    assert [button.text for button in cards] == ["👤 1. Алексей Иванов", "⛔ 2. Алексей Иванов"]
    assert cards[0].callback_data.endswith(":2001") and cards[1].callback_data.endswith(":2002")
    assert "⛔ — доступ к боту заблокирован" in message.reply_text.await_args.args[0]
    assert "Алексей Иванов" not in message.reply_text.await_args.args[0]


def test_repository_reads_bounded_page_without_changing_clients(db):
    _add_clients(db, count=12)
    session = db.get_session()
    try:
        total, page, clients = ClientRepository(session).get_clients_page(1, 5)
        assert (total, page) == (12, 1)
        assert [client.chat_id for client in clients] == [2006, 2007, 2008, 2009, 2010]
        assert session.query(Client).count() == 12
    finally:
        session.close()


@pytest.mark.parametrize("name_query", [None, "НетТакогоКлиента"])
def test_empty_repository_page_only_counts_and_clamps_page_to_zero(db, name_query):
    if name_query is not None:
        _add_clients(db, count=2)
    with db.get_session() as session, _selects(db) as statements:
        assert ClientRepository(session).get_clients_page(99, 5, name_query=name_query) == (0, 0, [])
    assert len(statements) == 1 and "count(" in statements[0].lower()


@pytest.mark.parametrize("manage", [False, True])
def test_empty_filtered_page_only_reads_count_and_keeps_search_navigation(db, manage):
    _add_clients(db, count=2)
    _, context, _, _ = _scenario()
    with _selects(db) as statements:
        text, markup = handlers._load_page(db, 99, context, manage=manage, name_query="НетТакогоКлиента")
    assert len(statements) == 1 and "count(" in statements[0].lower()
    assert "Найдено клиентов: 0" in text and "Совпадений нет" in text
    assert context.user_data[c.UD_ADMIN_CLIENT_SEARCH]["page"] == 0
    assert context.user_data[c.UD_ADMIN_CLIENT_SEARCH]["manage"] is manage
    assert {row[0].callback_data for row in markup.inline_keyboard} >= {
        "admin_clients:page:0", "admin_panel:clients",
    }
    assert not any(button.callback_data.startswith(("admin_clients:delete:", "admin_clients:purge:", "admin_access:"))
                   for row in markup.inline_keyboard for button in row)


def test_clients_registered_in_shared_conversation():
    from appointment_bot.handlers import admin_panel_handlers as panel
    from appointment_bot.main import build_conversation_handler
    entries = build_conversation_handler().entry_points
    command = next(handler for handler in entries
                   if isinstance(handler, CommandHandler) and "clients" in handler.commands)
    callback = next(handler for handler in entries
                    if isinstance(handler, CallbackQueryHandler) and handler.callback is panel.clients_callback)
    assert isinstance(command, CommandHandler) and "clients" in command.commands
    assert isinstance(callback, CallbackQueryHandler)
    assert command.callback is panel.dispatch and callback.callback is panel.clients_callback
    assert callback.pattern.fullmatch("admin_clients:page:1")
    assert callback.pattern.fullmatch("admin_clients:manage:1")
    assert not callback.pattern.fullmatch("select_cancel:deadbeef:0")
