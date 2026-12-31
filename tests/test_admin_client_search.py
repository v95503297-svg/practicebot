"""Private-admin name search through offline PTB routes and real temporary SQLite."""

from contextlib import asynccontextmanager
from copy import deepcopy
import inspect
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update

from appointment_bot.config import settings
from appointment_bot.database_models import Client, BlockedUser
from appointment_bot.handlers import admin_clients_handlers as clients, admin_panel_handlers as panel, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.repositories import ClientRepository
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


ADMIN, OTHER_ADMIN = 1001, 1002
NAMES = [
    "Алексей Иванов", "АЛЕКСЕЙ Петров", "алексей Сидоров", "Алексей Ким",
    "Алексей Смирнов", "Алексей Волков", "Алексей Соколов",
    "Мария Иванова", "Иван Алексеевич", "Ёлкин Семён",
]


def latest_output(app):
    for call in reversed(app.request.calls):
        if call["method"] in {"sendMessage", "editMessageText"}:
            return call["parameters"]
    return {}  # Expired callbacks may be answered with an alert only.


def callbacks(app):
    markup = latest_output(app).get("reply_markup", {})
    return [item["callback_data"] for row in markup.get("inline_keyboard", [])
            for item in row if "callback_data" in item]


def button(app, prefix, *, page=None):
    found = [value for value in callbacks(app) if (value == prefix or (prefix.endswith(":") and value.startswith(prefix)))
             and (page is None or value.endswith(":" + str(page)))]
    assert found, (prefix, page, callbacks(app))
    return found[0]


def visible_ids(app):
    # The compact list shows identities once, on the card buttons; IDs/details
    # are intentionally no longer repeated in its message body.
    return {int(value.rsplit(":", 1)[1]) for value in callbacks(app) if value.startswith("admin_card:open:")}


def total_is(app, count):
    assert re.search(r"(?:всего|найдено|совпадени[йя])[^\n]*\b" + str(count) + r"\b",
                     latest_output(app).get("text", ""), re.I)


@pytest.fixture
def search_ui(pause_ui, monkeypatch, mocker):
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN, OTHER_ADMIN])
    with pause_ui.scenario.db.get_session() as session:
        session.add_all(Client(chat_id=3001 + index, name=name, telegram_contact=f"@synthetic_{index}")
                        for index, name in enumerate(NAMES))
        session.commit()
    page_reads = mocker.spy(ClientRepository, "get_clients_page")

    @asynccontextmanager
    async def application():
        originals = {name: value for name, value in vars(clients).items() if inspect.isfunction(value)}
        async with pause_ui.application() as app:
            container = app.app.bot_data["di_container"]
            container.wire(modules=[clients])
            original_send = app.send

            async def send(text=None, **kwargs):
                await original_send(text, **{"user_id": ADMIN, **kwargs})

            app.send = send
            conversation = app.app.handlers[0][0]
            app.state = lambda user=ADMIN: conversation._conversations.get((user, user))
            try:
                yield app
            finally:
                container.unwire()
                for name, function in originals.items():
                    setattr(clients, name, function)
    return SimpleNamespace(application=application, db=pause_ui.scenario.db,
                           calendar=pause_ui.scenario.calendar, page_reads=page_reads)


async def search(app, query="Алексей", *, explicit=True):
    await app.send("/admin")
    await app.send(panel.CLIENT_BASE)
    assert app.state() is State.ADMIN_PANEL
    if explicit:
        await app.send(panel.SEARCH_CLIENTS)
        assert app.state() is State.ADMIN_CLIENT_SEARCH
    app.request.calls.clear()
    await app.send(query)
    assert app.state() is State.ADMIN_PANEL
    assert app.app.user_data[ADMIN][c.UD_ADMIN_SECTION] == "clients"


@pytest.mark.asyncio
@pytest.mark.parametrize("query,expected", [
    ("  аЛеКсЕй  ", {3001, 3002, 3003, 3004, 3005}),
    ("пЕТРОВ", {3002}), ("ЁЛКИН", {3010}), ("НетТакогоКлиента", set()),
])
async def test_search_matches_cyrillic_names_surnames_and_case_without_unrelated_clients(search_ui, query, expected):
    async with search_ui.application() as app:
        await search(app, query)
        assert visible_ids(app) == expected
        total_is(app, 7 if query.strip().casefold() == "алексей" else len(expected))
        state = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]
        assert state["query"] == query.strip()
        assert state["page"] == 0 and state["manage"] is False
        assert re.fullmatch(r"[0-9a-f]{16}", state["token"])
        assert not any(value.startswith(("admin_clients:delete:", "admin_clients:purge:")) for value in callbacks(app))
        assert latest_output(app).get("parse_mode") is None
        assert not search_ui.calendar.writes


@pytest.mark.asyncio
async def test_name_typed_in_client_section_searches_without_an_extra_button(search_ui):
    async with search_ui.application() as app:
        await search(app, "Петров", explicit=False)
        assert visible_ids(app) == {3002}
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Петров"


@pytest.mark.asyncio
async def test_search_pagination_legacy_refresh_and_management_preserve_the_filter(search_ui):
    async with search_ui.application() as app:
        await search(app)
        assert visible_ids(app) == {3001, 3002, 3003, 3004, 3005}
        legacy_refresh = button(app, "admin_clients:search_page:", page=1)
        await app.send(data=legacy_refresh)
        assert visible_ids(app) == {3006, 3007}
        total_is(app, 7)
        assert legacy_refresh not in callbacks(app)
        await app.send(data=legacy_refresh)
        assert visible_ids(app) == {3006, 3007}
        await app.send(data=button(app, "admin_clients:search_manage:", page=1))
        view = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENTS_VIEW]
        assert set(view["clients"]) == {"3006", "3007"}
        assert not any(value.startswith("admin_clients:purge:") for value in callbacks(app))
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Алексей"
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["manage"] is True
        assert all(len(value.encode()) <= 64 for value in callbacks(app))
        await app.send(data=button(app, "admin_clients:search_page:", page=1))
        assert visible_ids(app) == {3006, 3007}
        assert c.UD_ADMIN_CLIENTS_VIEW not in app.app.user_data[ADMIN]
        assert all(call.kwargs.get("name_query") == "Алексей" for call in search_ui.page_reads.call_args_list)


@pytest.mark.asyncio
async def test_filtered_list_keeps_context_tools_without_repeating_search_or_quick_booking(search_ui):
    async with search_ui.application() as app:
        await search(app, "Петров")
        actions = callbacks(app)
        assert "admin_clients:search" not in actions
        assert "admin_clients:close" not in actions
        assert not any(value.startswith("admin_book:pick:") for value in actions)
        assert button(app, "admin_clients:search_manage:", page=0)
        assert not any(value.startswith("admin_clients:search_page:") for value in actions)
        assert actions[-1] == "admin_panel:clients"
        assert "admin_clients:page:0" in actions
        await app.send(data=button(app, "admin_clients:search_manage:", page=0))
        assert not any(value.startswith("admin_clients:purge:") for value in callbacks(app))
        assert button(app, "admin_clients:search_page:", page=0)
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Петров"


@pytest.mark.asyncio
async def test_return_to_full_database_clears_query_and_invalidates_search_buttons(search_ui):
    async with search_ui.application() as app:
        await search(app, "Петров")
        stale = button(app, "admin_clients:search_manage:", page=0)
        await app.send(data=button(app, "admin_clients:page:0"))
        assert c.UD_ADMIN_CLIENT_SEARCH not in app.app.user_data[ADMIN]
        total_is(app, len(NAMES) + 2)  # Two synthetic profiles in the shared harness.
        assert visible_ids(app) == {101, 202, 3001, 3002, 3003}
        search_ui.page_reads.reset_mock()
        app.request.calls.clear()
        await app.send(data=stale)
        search_ui.page_reads.assert_not_called()
        assert not visible_ids(app)


@pytest.mark.asyncio
async def test_delete_preview_from_filtered_management_retains_filter_when_cancelled(search_ui):
    async with search_ui.application() as app:
        await search(app, "Петров")
        await app.send(data=button(app, "admin_clients:search_manage:", page=0))
        await app.send(data=button(app, "admin_clients:delete:"))
        assert "АЛЕКСЕЙ Петров" in latest_output(app)["text"]
        with search_ui.db.get_session() as session:
            assert session.get(Client, 3002) is not None
        await app.send(data=button(app, "admin_clients:cancel:"))
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Петров"
        assert set(app.app.user_data[ADMIN][c.UD_ADMIN_CLIENTS_VIEW]["clients"]) == {"3002"}
        assert not any(value.startswith("admin_clients:purge:") for value in callbacks(app))


@pytest.mark.asyncio
async def test_block_preview_cancel_returns_to_the_same_filtered_clients(search_ui):
    async with search_ui.application() as app:
        await search(app, "Петров")
        await app.send(data=button(app, "admin_clients:search_manage:", page=0))
        await app.send(data=button(app, "admin_access:block:"))
        assert "АЛЕКСЕЙ Петров" in latest_output(app)["text"]
        await app.send(data=button(app, "admin_access:cancel:"))
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Петров"
        assert set(app.app.user_data[ADMIN][c.UD_ADMIN_CLIENTS_VIEW]["clients"]) == {"3002"}
        assert not any(value.startswith("admin_clients:purge:") for value in callbacks(app))
        with search_ui.db.get_session() as session:
            assert session.get(BlockedUser, 3002) is None


@pytest.mark.asyncio
async def test_forged_purge_for_a_filtered_view_is_rejected_even_with_valid_view_token(search_ui, monkeypatch):
    async with search_ui.application() as app:
        await search(app, "Петров")
        await app.send(data=button(app, "admin_clients:search_manage:", page=0))
        token = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENTS_VIEW]["token"]
        delete = AsyncMock(side_effect=AssertionError("Search must not authorize whole-database purge"))
        monkeypatch.setattr(app.scheduler, "delete_client_profiles", delete)
        await app.send(data=f"admin_clients:purge:{token}")
        delete.assert_not_awaited()
        assert c.UD_ADMIN_CLIENT_DELETE not in app.app.user_data[ADMIN]
        assert not any(value.startswith(("admin_clients:next:", "admin_clients:confirm:")) for value in callbacks(app))
        with search_ui.db.get_session() as session:
            assert session.query(Client).count() == len(NAMES) + 2


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["new-query", "main-menu", "other-admin", "restart"])
async def test_old_or_foreign_search_callback_never_falls_back_to_an_unfiltered_database(search_ui, interruption):
    callback = None
    async with search_ui.application() as app:
        await search(app)
        callback = button(app, "admin_clients:search_page:", page=1)
        if interruption == "new-query":
            await app.send("Петров")
            assert visible_ids(app) == {3002}
        elif interruption == "main-menu":
            await app.send(panel.MAIN)
            assert app.state() is State.CHOOSING
            assert c.UD_ADMIN_CLIENT_SEARCH not in app.app.user_data[ADMIN]
        if interruption != "restart":
            search_ui.page_reads.reset_mock()
            app.request.calls.clear()
            await app.send(data=callback, user_id=OTHER_ADMIN if interruption == "other-admin" else ADMIN)
            search_ui.page_reads.assert_not_called()
            assert not visible_ids(app)
    if interruption == "restart":
        async with search_ui.application() as app:
            search_ui.page_reads.reset_mock()
            await app.send(data=callback)
            search_ui.page_reads.assert_not_called()
            assert not visible_ids(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["section", "legacy-callback"])
async def test_new_search_is_in_parent_section_and_legacy_callback_remains_safe(search_ui, entry):
    async with search_ui.application() as app:
        await search(app, "Петров")
        search_ui.page_reads.reset_mock()
        assert "admin_clients:search" not in callbacks(app)
        if entry == "section":
            await app.send(data=button(app, "admin_panel:clients"))
            await app.send(panel.SEARCH_CLIENTS)
        else:
            await app.send(data="admin_clients:search")
        assert app.state() is State.ADMIN_CLIENT_SEARCH
        search_ui.page_reads.assert_not_called()
        assert c.UD_ADMIN_CLIENT_SEARCH not in app.app.user_data[ADMIN]
        await app.send("Ёлкин")
        assert visible_ids(app) == {3010}


@pytest.mark.asyncio
@pytest.mark.parametrize("section", [panel.SCHEDULE, panel.MAILINGS, panel.SYSTEM])
async def test_plain_name_outside_client_section_does_not_query_client_database(search_ui, section):
    async with search_ui.application() as app:
        await app.send("/admin")
        await app.send(section)
        await app.send("Алексей")
        search_ui.page_reads.assert_not_called()
        assert c.UD_ADMIN_CLIENT_SEARCH not in app.app.user_data[ADMIN]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["input", "results"])
async def test_edited_message_never_starts_or_replaces_a_search(search_ui, stage):
    async with search_ui.application() as app:
        await search(app, "Петров")
        if stage == "input":
            await app.send(panel.SEARCH_CLIENTS)
        before = deepcopy(app.app.user_data[ADMIN])
        search_ui.page_reads.reset_mock()
        edited = Update.de_json({
            "update_id": 9000, "edited_message": {"message_id": 999, "date": 1, "edit_date": 2,
                "from": {"id": ADMIN, "is_bot": False, "first_name": "Synthetic admin"},
                "chat": {"id": ADMIN, "type": "private"}, "text": "Алексей"},
        }, app.app.bot)
        await app.app.process_update(edited)
        search_ui.page_reads.assert_not_called()
        assert app.app.user_data[ADMIN] == before


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["   ", "я" * 101, "Алексей\nИванов"])
async def test_invalid_search_text_keeps_input_without_querying_database(search_ui, query):
    async with search_ui.application() as app:
        await app.send(panel.SEARCH_CLIENTS)
        await app.send(query)
        assert app.state() is State.ADMIN_CLIENT_SEARCH
        search_ui.page_reads.assert_not_called()
        assert c.UD_ADMIN_CLIENT_SEARCH not in app.app.user_data[ADMIN]


def forbidden_context(*, user=ADMIN, chat_type="private", chat_id=None, callback=None):
    message = SimpleNamespace(text="Алексей", reply_text=AsyncMock())
    query = SimpleNamespace(data=callback, message=message, answer=AsyncMock(), edit_message_text=AsyncMock()) if callback else None
    update = SimpleNamespace(message=None if query else message, callback_query=query,
        effective_message=message, effective_user=SimpleNamespace(id=user),
        effective_chat=SimpleNamespace(id=user if chat_id is None else chat_id, type=chat_type))
    context = SimpleNamespace(user_data={c.UD_ADMIN_SECTION: "clients"}, args=[], bot_data={})
    return update, context


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [{"user": 99999}, {"chat_type": "supergroup", "chat_id": -100}, {"chat_id": 22222}])
async def test_name_receiver_authorizes_before_calling_client_reader(access, mocker):
    update, context = forbidden_context(**access)
    read = mocker.patch.object(clients, "list_clients", new_callable=AsyncMock)
    await panel.receive_client_search(update, context)
    read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [{"user": 99999}, {"chat_type": "group", "chat_id": -100}, {"chat_id": 22222}])
@pytest.mark.parametrize("callback", [None, "admin_clients:search_page:0123456789abcdef:0", "admin_clients:search_manage:0123456789abcdef:0"])
async def test_client_reader_checks_private_admin_access_before_search_database(access, callback):
    update, context = forbidden_context(callback=callback, **access)
    database = Mock()
    await clients.list_clients(update, context, db=database, name_query="Алексей")
    database.get_session.assert_not_called()


@pytest.mark.asyncio
async def test_clients_command_still_rejects_a_name_as_its_page_argument():
    update, context = forbidden_context()
    update.message.text = "/clients Алексей"
    context.args = ["Алексей"]
    database = Mock()
    await clients.list_clients(update, context, db=database)
    database.get_session.assert_not_called()
    assert "Использование: /clients" in update.message.reply_text.await_args.args[0]
