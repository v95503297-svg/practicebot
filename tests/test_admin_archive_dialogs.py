"""Archive visibility through real private PTB routes, CAS storage and fake Calendar reads."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import text
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import client_archive as archive, client_card, google_calendar_client, texts
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.containers import Container
from appointment_bot.database_models import BlockedUser, Client, ClientArchive, NotificationOutbox, RecurringBooking
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.handlers import admin_archive_handlers as handlers, admin_clients_handlers as clients
from appointment_bot.handlers import admin_panel_handlers as panel, constants as c, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler, register_update_guards
from appointment_bot.repositories import DatabaseOperationError
from scenario_support import _clone_scenario_database
from test_admin_absence_dialogs import ADMIN, OTHER, Driver
from test_menu_scenarios import OfflineTelegramRequest


CLIENT = 101


def event(event_id="owned", owner=CLIENT):
    start = dt.datetime.now(DEFAULT_TIMEZONE).replace(hour=12, minute=0, second=0, microsecond=0) + dt.timedelta(days=2)
    return {"id": event_id, "etag": '"synthetic-v1"', "status": "confirmed",
            "summary": "Клиент записан (Алексей Иванов)",
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
            "extendedProperties": {"private": {"telegram_chat_id": str(owner)}}}


@pytest.fixture
def archive_ui(tmp_path, migrated_scenario_template, monkeypatch):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "archive-dialog.sqlite3")
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN, 1002])
    events = [event(), event("foreign", 202)]
    with db.get_session() as session:
        session.add_all([Client(chat_id=CLIENT, name="Алексей Иванов", reminder_hours=24, second_reminder_hours=1),
                         Client(chat_id=202, name="Мария Петрова"), Client(chat_id=303, name="Алексей Сидоров")])
        session.commit()
        session.add(RecurringBooking(chat_id=CLIENT, day_of_week=2, time="12:00"))
        session.commit()
    listing = AsyncMock(side_effect=lambda *args, **kwargs: deepcopy(events))
    monkeypatch.setattr(archive.calendar, "list_events", listing)
    monkeypatch.setattr(client_card.calendar, "get_raw_user_appointments", AsyncMock(side_effect=lambda chat_id: [
        deepcopy(item) for item in events if item["extendedProperties"]["private"]["telegram_chat_id"] == str(chat_id)
    ]))
    denied = AsyncMock(side_effect=AssertionError("Archive UI cannot perform Calendar writes or load real credentials"))
    monkeypatch.setattr(google_calendar_client, "get_valid_token", denied)
    for name in ("create_event", "update_event", "delete_event"):
        monkeypatch.setattr(archive.calendar, name, denied)
    service = archive.ClientArchiveService(db)
    service.preview = AsyncMock(wraps=service.preview)
    service.set_archived = Mock(wraps=service.set_archived)
    monkeypatch.setattr(handlers, "_service", lambda _context: service)
    container = Container()
    container.db.override(db)
    originals = {name: function for name, function in vars(clients).items() if inspect.isfunction(function)}
    container.wire(modules=[clients])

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
            yield Driver(app, conversation, request, errors)
        assert not errors and not request.unexpected

    try:
        yield SimpleNamespace(db=db, application=application, service=service, events=events, listing=listing)
        denied.assert_not_awaited()
    finally:
        container.unwire()
        for name, function in originals.items():
            setattr(clients, name, function)
        db.engine.dispose()


def actions(app):
    return [button["callback_data"] for row in app.output.get("reply_markup", {}).get("inline_keyboard", [])
            for button in row if "callback_data" in button]


def visible_ids(app):
    return {int(value.rsplit(":", 1)[1]) for value in actions(app) if value.startswith("admin_card:open:")}


async def open_list(app, *, archived=False, query=None):
    await app.send("/admin")
    await app.send(panel.CLIENT_BASE)
    await app.send(panel.ARCHIVE_CLIENTS if archived else panel.CLIENTS)
    if query is not None:
        await app.send(query)


async def open_card(app, *, archived=False, query=None):
    await open_list(app, archived=archived, query=query)
    value = next(value for value in actions(app) if value.startswith("admin_card:open:") and value.endswith(f":{CLIENT}"))
    data, message_id = app.button(value)
    await app.send(data=data, message_id=message_id)
    assert app.state is State.ADMIN_CLIENT_CARD


async def archive_preview(app):
    await open_card(app)
    await app.click("admin_card:archive:")
    assert app.state is State.ADMIN_CLIENT_ARCHIVE
    return app.button("admin_archive:confirm:")


def state(ui):
    with ui.db.get_session() as session:
        row = session.execute(text("SELECT archived, version FROM client_archives WHERE chat_id = :id"), {"id": CLIENT}).first()
        return tuple(row) if row else (0, None)


def operational_state(ui):
    with ui.db.get_session() as session:
        client = session.get(Client, CLIENT)
        rule = session.query(RecurringBooking).filter_by(chat_id=CLIENT).one()
        return (client.name, client.reminder_hours, client.second_reminder_hours,
                rule.id, rule.day_of_week, rule.time,
                session.get(BlockedUser, CLIENT) is not None, session.query(NotificationOutbox).count())


def prearchive(ui):
    snapshot = ui.service.snapshot(ADMIN, CLIENT)
    ui.service.set_archived(ADMIN, snapshot, True)
    ui.service.set_archived.reset_mock()


@pytest.mark.asyncio
async def test_archive_warns_about_meetings_and_rule_then_changes_visibility_only(archive_ui):
    before, calendar_before = operational_state(archive_ui), deepcopy(archive_ui.events)
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        assert state(archive_ui)[0] == 0
        archive_ui.service.set_archived.assert_not_called()
        assert "регуляр" in app.output["text"].lower()
        assert "365 дней: 1" in app.output["text"]
        assert app.output.get("parse_mode") is None
        # Editing a protected message preserves protection; Telegram's edit
        # method does not accept protect_content again.
        original = next(call for call in app.request.calls if call["method"] == "sendMessage"
                        and call["result"]["message_id"] == message_id)
        assert original["parameters"]["protect_content"] is True
        await app.send(data=data, message_id=message_id)
        assert state(archive_ui)[0] == 1
        archive_ui.service.set_archived.assert_called_once()
        assert operational_state(archive_ui) == before
        assert archive_ui.events == calendar_before
        assert all(call["parameters"].get("chat_id", ADMIN) == ADMIN for call in app.request.calls)
        await open_list(app, query="Алексей")
        assert visible_ids(app) == {303}
        await open_list(app, archived=True, query="Алексей")
        assert visible_ids(app) == {CLIENT}
        await app.send(data=data, message_id=message_id)
        archive_ui.service.set_archived.assert_called_once()


@pytest.mark.asyncio
async def test_restoring_from_archive_card_is_one_click_and_does_not_read_warning_calendar(archive_ui):
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        await app.send(data=data, message_id=message_id)
        previous_version = state(archive_ui)[1]
        await open_card(app, archived=True)
        assert any(value.startswith("admin_card:restore:") for value in actions(app))
        assert not any(value.startswith("admin_card:archive:") for value in actions(app))
        archive_ui.service.preview.reset_mock()
        before = operational_state(archive_ui)
        await app.click("admin_card:restore:")
        assert state(archive_ui)[0] == 0 and state(archive_ui)[1] != previous_version
        archive_ui.service.preview.assert_not_awaited()
        assert operational_state(archive_ui) == before
        await open_list(app, query="Алексей")
        assert visible_ids(app) == {CLIENT, 303}
        await open_list(app, archived=True)
        assert visible_ids(app) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["restore_rearchive", "identical_recreated_profile", "already_restored"])
async def test_old_restore_button_cannot_change_new_archive_version(archive_ui, replacement):
    prearchive(archive_ui)
    async with archive_ui.application() as app:
        await open_card(app, archived=True)
        stale_data, message_id = app.button("admin_card:restore:")
        old_version = state(archive_ui)[1]
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["archive_version"] == old_version
        if replacement == "identical_recreated_profile":
            with archive_ui.db.get_session() as session:
                session.query(RecurringBooking).filter_by(chat_id=CLIENT).delete()
                session.query(ClientArchive).filter_by(chat_id=CLIENT).delete()
                session.query(Client).filter_by(chat_id=CLIENT).delete()
                session.commit()
                session.add(Client(chat_id=CLIENT, name="Алексей Иванов", reminder_hours=24,
                                   second_reminder_hours=1))
                session.commit()
        else:
            archive_ui.service.set_archived(1002, archive_ui.service.snapshot(1002, CLIENT), False)
        if replacement != "already_restored":
            archive_ui.service.set_archived(1002, archive_ui.service.snapshot(1002, CLIENT), True)
        expected = state(archive_ui)
        assert expected[1] != old_version
        before = operational_state(archive_ui) if replacement != "identical_recreated_profile" else None
        archive_ui.service.set_archived.reset_mock()
        await app.send(data=stale_data, message_id=message_id)
        assert state(archive_ui) == expected
        archive_ui.service.set_archived.assert_not_called()
        assert "Карточка устарела" in app.output["text"]
        if before is not None:
            assert operational_state(archive_ui) == before
        # Reopen the current card to make a new, explicit restoration decision.
        await app.click("admin_archive:card:")
        if replacement != "already_restored":
            await app.click("admin_card:restore:")
            assert state(archive_ui)[0] == 0
            archive_ui.service.set_archived.assert_called_once()


@pytest.mark.asyncio
async def test_restore_card_without_saved_version_is_rejected(archive_ui):
    prearchive(archive_ui)
    async with archive_ui.application() as app:
        await open_card(app, archived=True)
        app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD].pop("archive_version")
        before = state(archive_ui)
        await app.click("admin_card:restore:")
        assert state(archive_ui) == before
        archive_ui.service.set_archived.assert_not_called()
        assert "Карточка устарела" in app.output["text"]


@pytest.mark.asyncio
async def test_cancel_preview_preserves_every_operational_setting(archive_ui):
    before = operational_state(archive_ui)
    async with archive_ui.application() as app:
        await archive_preview(app)
        await app.click("admin_archive:card:")
        assert state(archive_ui)[0] == 0
        assert operational_state(archive_ui) == before
        archive_ui.service.set_archived.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"user_id": OTHER}, {"user_id": 1002}, {"chat_id": OTHER},
                                      {"chat_type": "group", "chat_id": -123}])
async def test_archive_confirmation_cannot_be_reused_by_other_user_or_chat(archive_ui, identity):
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        count = archive_ui.service.preview.await_count
        await app.send(data=data, message_id=message_id, **identity)
        assert state(archive_ui)[0] == 0
        archive_ui.service.set_archived.assert_not_called()
        assert archive_ui.service.preview.await_count == count


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["profile", "rule", "meeting", "new_meeting"])
async def test_changed_warning_snapshot_requires_new_confirmation(archive_ui, change):
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        if change in {"profile", "rule"}:
            with archive_ui.db.get_session() as session:
                if change == "profile":
                    session.get(Client, CLIENT).name = "Изменённый клиент"
                else:
                    session.query(RecurringBooking).filter_by(chat_id=CLIENT).one().time = "14:00"
                session.commit()
        elif change == "meeting":
            archive_ui.events[0]["start"]["dateTime"] = (dt.datetime.fromisoformat(
                archive_ui.events[0]["start"]["dateTime"]) + dt.timedelta(minutes=10)).isoformat()
        else:
            archive_ui.events.append(event("new-owned"))
        await app.send(data=data, message_id=message_id)
        assert state(archive_ui)[0] == 0
        archive_ui.service.set_archived.assert_not_called()
        assert app.button("admin_archive:confirm:")[0] != data
        await app.send(data=data, message_id=message_id)
        archive_ui.service.set_archived.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initial", "confirmation"])
async def test_calendar_error_is_not_an_empty_warning_list_or_permission_to_archive(archive_ui, phase):
    async with archive_ui.application() as app:
        if phase == "confirmation":
            data, message_id = await archive_preview(app)
        else:
            await open_card(app)
        archive_ui.listing.side_effect = CalendarServiceError("Sensitive Calendar payload")
        if phase == "confirmation":
            await app.send(data=data, message_id=message_id)
        else:
            await app.click("admin_card:archive:")
        assert "Sensitive Calendar payload" not in app.output["text"]
        assert not any(value.startswith("admin_archive:confirm:") for value in actions(app))
        assert state(archive_ui)[0] == 0
        archive_ui.service.set_archived.assert_not_called()


@pytest.mark.asyncio
async def test_deleted_profile_between_preview_and_confirmation_is_not_recreated(archive_ui):
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        with archive_ui.db.get_session() as session:
            session.query(RecurringBooking).filter_by(chat_id=CLIENT).delete()
            session.delete(session.get(Client, CLIENT))
            session.commit()
        await app.send(data=data, message_id=message_id)
        archive_ui.service.set_archived.assert_not_called()
        with archive_ui.db.get_session() as session:
            assert session.get(Client, CLIENT) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_text", ["/admin", "/cancel", panel.BACK_TO_CLIENTS, panel.SCHEDULE])
async def test_exit_invalidates_archive_confirmation(archive_ui, exit_text):
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        await app.send(exit_text)
        assert c.UD_ADMIN_CLIENT_ARCHIVE not in app.app.user_data[ADMIN]
        await app.send(data=data, message_id=message_id)
        assert state(archive_ui)[0] == 0
        archive_ui.service.set_archived.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initial", "confirmation"])
async def test_exit_during_preview_await_never_restores_abandoned_confirmation(archive_ui, phase):
    async with archive_ui.application() as app:
        if phase == "confirmation":
            data, message_id = await archive_preview(app)
        else:
            await open_card(app)
            data, message_id = app.button("admin_card:archive:")
        original = archive_ui.service.preview.side_effect or archive_ui.service.preview._mock_wraps
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        archive_ui.service.preview.side_effect = delayed
        pending = asyncio.create_task(app.send(data=data, message_id=message_id))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await app.send("/admin")
        finally:
            release.set()
            await asyncio.wait_for(pending, timeout=2)
        assert c.UD_ADMIN_CLIENT_ARCHIVE not in app.app.user_data[ADMIN]
        assert state(archive_ui)[0] == 0
        archive_ui.service.set_archived.assert_not_called()


@pytest.mark.asyncio
async def test_expired_and_cold_confirmation_cannot_archive(archive_ui):
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_ARCHIVE]["expires"] = 0
        await app.send(data=data, message_id=message_id)
        assert state(archive_ui)[0] == 0
    async with archive_ui.application() as restarted:
        await restarted.send(data=data, message_id=message_id)
        assert state(archive_ui)[0] == 0
        archive_ui.service.set_archived.assert_not_called()


@pytest.mark.asyncio
async def test_archive_confirmation_is_consumed_before_calendar_wait(archive_ui):
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        original = archive_ui.service.preview._mock_wraps
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        archive_ui.service.preview.side_effect = delayed
        calls_before = archive_ui.service.preview.await_count
        pending = asyncio.create_task(app.send(data=data, message_id=message_id))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await app.send(data=data, message_id=message_id)
            assert archive_ui.service.preview.await_count == calls_before + 1
            archive_ui.service.set_archived.assert_not_called()
        finally:
            release.set()
            await asyncio.wait_for(pending, timeout=2)
        archive_ui.service.set_archived.assert_called_once()
        assert state(archive_ui)[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["archive", "restore"])
async def test_error_after_committed_state_change_does_not_offer_blind_retry(archive_ui, operation):
    if operation == "restore":
        prearchive(archive_ui)
    async with archive_ui.application() as app:
        if operation == "archive":
            data, message_id = await archive_preview(app)
        else:
            await open_card(app, archived=True)
            data, message_id = app.button("admin_card:restore:")
        original = archive_ui.service.set_archived._mock_wraps

        def ambiguous(*args, **kwargs):
            original(*args, **kwargs)
            raise DatabaseOperationError("Sensitive committed SQL payload")

        archive_ui.service.set_archived.side_effect = ambiguous
        await app.send(data=data, message_id=message_id)
        assert state(archive_ui)[0] == int(operation == "archive")
        assert "Sensitive committed SQL payload" not in app.output["text"]
        assert not any(value.startswith(("admin_archive:retry:", "admin_archive:confirm:")) for value in actions(app))
        await app.send(data=data, message_id=message_id)
        archive_ui.service.set_archived.assert_called_once()


@pytest.mark.asyncio
async def test_archive_and_restore_keep_existing_block_independent(archive_ui):
    with archive_ui.db.get_session() as session:
        session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
        session.commit()
    before = operational_state(archive_ui)
    async with archive_ui.application() as app:
        data, message_id = await archive_preview(app)
        await app.send(data=data, message_id=message_id)
        assert state(archive_ui)[0] == 1
        await open_card(app, archived=True)
        assert not any(value.startswith(("admin_card:book:", "admin_card:move:")) for value in actions(app))
        await app.click("admin_card:restore:")
        assert state(archive_ui)[0] == 0
        assert operational_state(archive_ui) == before


@pytest.mark.asyncio
async def test_archived_unblocked_client_can_still_open_own_profile(archive_ui):
    prearchive(archive_ui)
    async with archive_ui.application() as app:
        await app.send(texts.PROFILE_MENU_TEXT, user_id=CLIENT)
        assert app.conversation._conversations[(CLIENT, CLIENT)] is State.PROFILE_MENU
        await app.send(texts.PROFILE_SETTINGS_TEXT, user_id=CLIENT)
        assert app.conversation._conversations[(CLIENT, CLIENT)] is State.EDIT_INFO_MENU
        assert "Алексей Иванов" in app.output["text"]
        assert state(archive_ui)[0] == 1
        archive_ui.service.set_archived.assert_not_called()


@pytest.mark.asyncio
async def test_archive_search_pagination_and_card_return_keep_the_same_scope(archive_ui):
    prearchive(archive_ui)
    extra_ids = set(range(7001, 7008))
    with archive_ui.db.get_session() as session:
        session.add_all(Client(chat_id=chat_id, name=f"Алексей Архивный {chat_id}") for chat_id in extra_ids)
        session.commit()
    for chat_id in extra_ids:
        archive_ui.service.set_archived(ADMIN, archive_ui.service.snapshot(ADMIN, chat_id), True)
    archive_ui.service.set_archived.reset_mock()
    expected = extra_ids | {CLIENT}
    async with archive_ui.application() as app:
        await open_list(app, archived=True, query="Алексей")
        first_page = visible_ids(app)
        next_page = next(value for value in actions(app) if value.startswith("admin_clients:search_page:") and value.endswith(":1"))
        await app.send(data=next_page)
        second_page = visible_ids(app)
        assert first_page.isdisjoint(second_page)
        assert first_page | second_page == expected
        assert 303 not in first_page | second_page
        data, message_id = app.button(next(value for value in actions(app) if value.startswith("admin_card:open:")))
        await app.send(data=data, message_id=message_id)
        assert any(value.startswith("admin_card:restore:") for value in actions(app))
        await app.click("admin_card:list:")
        assert visible_ids(app) == second_page
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Алексей"
        archive_ui.service.set_archived.assert_not_called()
