"""Private, explicit recipient selection through offline Telegram routing."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import broadcast_audience as audience, google_calendar_client
from appointment_bot.broadcast_models import BROADCAST_PENDING, BroadcastProgress
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.handlers import admin_target_broadcast_handlers as handlers
from appointment_bot.handlers import admin_panel_handlers as panel, constants as c, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler, register_update_guards
from appointment_bot.repositories import DatabaseOperationError
from scenario_support import _clone_scenario_database
from test_admin_absence_dialogs import ADMIN, OTHER, Driver
from test_menu_scenarios import OfflineTelegramRequest


TODAY = dt.date(2030, 9, 11)
TEXT = "Встреча состоится по прежней ссылке. <Спасибо!>"


class FrozenDateTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        instant = DEFAULT_TIMEZONE.localize(dt.datetime.combine(TODAY, dt.time(10)))
        return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)


def recipient(chat_id=101, name="Алексей Иванов"):
    return audience.BroadcastAudienceRecipient(chat_id, name, f"@synthetic_{chat_id}", 12)


@pytest.fixture
def target_ui(tmp_path, migrated_scenario_template, monkeypatch):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "target-broadcast.sqlite3")
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN, 1002])
    monkeypatch.setattr(handlers, "dt", SimpleNamespace(datetime=FrozenDateTime, timedelta=dt.timedelta))
    denied = AsyncMock(side_effect=AssertionError("Real Calendar access is forbidden"))
    monkeypatch.setattr(google_calendar_client, "get_valid_token", denied)
    state = SimpleNamespace(recipients=(recipient(), recipient(202, "Мария Петрова")))

    async def current(admin, first, last):
        assert admin == ADMIN
        return audience.BroadcastAudienceSnapshot(first, last, state.recipients)

    preview = AsyncMock(side_effect=current)
    monkeypatch.setattr(audience.BroadcastAudienceService, "preview", preview)
    progress = BroadcastProgress(41, BROADCAST_PENDING, 2, 0, 0, 2)
    service = SimpleNamespace(create=Mock(return_value=progress), run=AsyncMock())
    scheduled = []

    def create_task(app, coroutine, **kwargs):
        # Exercise task dispatch without running a real sender or leaking an
        # unawaited coroutine from Application's deliberately unstarted queue.
        scheduled.append(kwargs)
        coroutine.close()

    monkeypatch.setattr(Application, "create_task", create_task)

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=db, broadcast_service=service)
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
        yield SimpleNamespace(application=application, db=db, state=state,
                              preview=preview, service=service, scheduled=scheduled)
        denied.assert_not_awaited()
    finally:
        db.engine.dispose()


def actions(app):
    return [button["callback_data"] for row in app.output.get("reply_markup", {}).get("inline_keyboard", [])
            for button in row if "callback_data" in button]


def draft(app):
    return app.app.user_data[ADMIN][c.UD_ADMIN_TARGET_BROADCAST]


async def open_recipients(app, dates="11.09.2030"):
    await app.send("/admin")
    await app.send(panel.MAILINGS)
    await app.send(panel.TARGET_BROADCAST)
    assert app.state is State.ADMIN_TARGET_BROADCAST
    await app.send(dates)


async def prepare_confirmation(app, text=TEXT):
    await open_recipients(app)
    await app.click("target_broadcast:write:")
    await app.send(text)
    return app.button("target_broadcast:send:")


@pytest.mark.asyncio
async def test_entry_belongs_to_existing_mailings_section_and_is_read_only(target_ui):
    async with target_ui.application() as app:
        await app.send("/admin")
        await app.send(panel.MAILINGS)
        assert panel.TARGET_BROADCAST in [button["text"] for row in app.output["reply_markup"]["keyboard"] for button in row]
        await app.send(panel.TARGET_BROADCAST)
        assert app.state is State.ADMIN_TARGET_BROADCAST
        assert draft(app)["stage"] == "dates"
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SECTION] == "broadcast"
        assert any(value.startswith("target_broadcast:today:") for value in actions(app))
        assert any(value.startswith("target_broadcast:tomorrow:") for value in actions(app))
        target_ui.preview.assert_not_awaited()
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"user_id": OTHER}, {"chat_id": OTHER}, {"chat_type": "group", "chat_id": -123}])
@pytest.mark.parametrize("callback", [False, True])
async def test_only_private_therapist_can_enter_or_use_callbacks(target_ui, identity, callback):
    async with target_ui.application() as app:
        await app.send(None if callback else panel.TARGET_BROADCAST,
                       data="target_broadcast:today:0000000000000000" if callback else None, **identity)
        target_ui.preview.assert_not_awaited()
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled


@pytest.mark.asyncio
@pytest.mark.parametrize("value,first,last", [
    ("11.09.2030", TODAY, TODAY),
    ("11.09.2030 — 14.09.2030", TODAY, dt.date(2030, 9, 14)),
])
async def test_dates_preview_exact_period_and_protect_recipient_names(target_ui, value, first, last):
    async with target_ui.application() as app:
        await open_recipients(app, value)
        target_ui.preview.assert_awaited_once_with(ADMIN, first, last)
        assert draft(app)["stage"] == "recipients"
        assert "Алексей Иванов" in app.output["text"] and "Мария Петрова" in app.output["text"]
        assert app.output.get("parse_mode") is None
        assert app.output["protect_content"] is True
        assert any(value.startswith("target_broadcast:write:") for value in actions(app))
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("action,delta", [("today", 0), ("tomorrow", 1)])
async def test_date_shortcuts_use_moscow_day(target_ui, action, delta):
    async with target_ui.application() as app:
        await app.send(panel.TARGET_BROADCAST)
        await app.click(f"target_broadcast:{action}:")
        day = TODAY + dt.timedelta(days=delta)
        target_ui.preview.assert_awaited_once_with(ADMIN, day, day)
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["hello", "31.02.2030", "14.09.2030 — 11.09.2030", "11.09.2030 — 11.09.2032"])
async def test_invalid_range_never_reads_calendar_or_queues_messages(target_ui, value):
    async with target_ui.application() as app:
        await app.send(panel.TARGET_BROADCAST)
        await app.send(value)
        assert draft(app)["stage"] == "dates"
        target_ui.preview.assert_not_awaited()
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
async def test_empty_period_cannot_be_turned_into_a_whole_database_broadcast(target_ui):
    target_ui.state.recipients = ()
    async with target_ui.application() as app:
        await open_recipients(app)
        assert not any(value.startswith("target_broadcast:write:") for value in actions(app))
        token = actions(app)[0].rsplit(":", 1)[-1]
        await app.send(data=f"target_broadcast:write:{token}")
        await app.send(TEXT)
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled


@pytest.mark.asyncio
async def test_recipient_pagination_is_bounded_and_does_not_send(target_ui):
    target_ui.state.recipients = tuple(recipient(3000 + index, f"Клиент {index:02d}") for index in range(25))
    async with target_ui.application() as app:
        await open_recipients(app)
        first_page = app.output["text"]
        await app.click("target_broadcast:page_1:")
        assert app.output["text"] != first_page
        assert len(app.output["text"].encode("utf-16-le")) // 2 <= 4096
        assert len(actions(app)) < 10
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["a" * 3000, "🙂" * 1500])
async def test_message_accepts_limit_in_utf16_without_parsing_markup(target_ui, text):
    async with target_ui.application() as app:
        await prepare_confirmation(app, text)
        assert draft(app)["stage"] == "confirm"
        assert app.output.get("parse_mode") is None
        assert len(app.output["text"].encode("utf-16-le")) // 2 <= 4096
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["a" * 3001, "🙂" * 1501, "   "])
async def test_invalid_message_keeps_draft_without_confirmation(target_ui, text):
    async with target_ui.application() as app:
        await open_recipients(app)
        await app.click("target_broadcast:write:")
        await app.send(text)
        assert draft(app)["stage"] == "message"
        assert not any(value.startswith("target_broadcast:send:") for value in actions(app))
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
async def test_confirmation_rechecks_then_queues_only_explicit_ids_and_cannot_replay(target_ui):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        target_ui.service.create.assert_not_called()
        assert target_ui.preview.await_count == 1
        await app.send(data=data, message_id=message_id)
        assert target_ui.preview.await_count == 2
        target_ui.service.create.assert_called_once_with(ADMIN, TEXT, recipient_ids=(101, 202))
        target_ui.service.run.assert_called_once_with(41, app.app.bot)
        assert len(target_ui.scheduled) == 1
        assert c.UD_ADMIN_TARGET_BROADCAST not in app.app.user_data[ADMIN]
        await app.send(data=data, message_id=message_id)
        target_ui.service.create.assert_called_once()
        assert len(target_ui.scheduled) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["name", "telegram_contact", "reminder_hours", "added", "removed", "empty"])
async def test_any_recipient_snapshot_change_requires_new_review_not_a_send(target_ui, change):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        if change in {"name", "telegram_contact", "reminder_hours"}:
            new_value = 3 if change == "reminder_hours" else "Updated synthetic field"
            target_ui.state.recipients = (replace(target_ui.state.recipients[0], **{change: new_value}),
                                          target_ui.state.recipients[1])
        elif change == "added":
            target_ui.state.recipients += (recipient(303, "Третий клиент"),)
        elif change == "removed":
            target_ui.state.recipients = target_ui.state.recipients[:1]
        else:
            target_ui.state.recipients = ()
        await app.send(data=data, message_id=message_id)
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled
        assert draft(app)["stage"] == "recipients"
        await app.send(data=data, message_id=message_id)
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
async def test_failed_fresh_read_is_not_treated_as_unchanged_or_empty(target_ui):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        target_ui.preview.side_effect = audience.BroadcastAudienceError("Private Calendar failure payload")
        await app.send(data=data, message_id=message_id)
        assert "Private Calendar failure payload" not in app.output["text"]
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled
        await app.send(data=data, message_id=message_id)
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
async def test_send_token_is_consumed_before_fresh_read_await(target_ui):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(admin, first, last):
            entered.set()
            await release.wait()
            return audience.BroadcastAudienceSnapshot(first, last, target_ui.state.recipients)

        target_ui.preview.side_effect = delayed
        first = asyncio.create_task(app.send(data=data, message_id=message_id))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await app.send(data=data, message_id=message_id)
            assert target_ui.preview.await_count == 2
            target_ui.service.create.assert_not_called()
        finally:
            release.set()
            await asyncio.wait_for(first, timeout=2)
        target_ui.service.create.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_text", ["/admin", "/cancel", panel.BACK_TO_MAILINGS, panel.CLIENT_BASE])
async def test_leaving_the_flow_clears_draft_and_invalidates_old_send(target_ui, exit_text):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        await app.send(exit_text)
        assert c.UD_ADMIN_TARGET_BROADCAST not in app.app.user_data[ADMIN]
        await app.send(data=data, message_id=message_id)
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled


@pytest.mark.asyncio
async def test_cold_application_never_accepts_previous_send_button(target_ui):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
    async with target_ui.application() as restarted:
        await restarted.send(data=data, message_id=message_id)
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initial-preview", "send"])
async def test_leaving_during_calendar_read_does_not_restore_draft_or_send(target_ui, phase):
    async with target_ui.application() as app:
        if phase == "send":
            data, message_id = await prepare_confirmation(app)
        else:
            await app.send(panel.TARGET_BROADCAST)
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(admin, first, last):
            entered.set()
            await release.wait()
            return audience.BroadcastAudienceSnapshot(first, last, target_ui.state.recipients)

        target_ui.preview.side_effect = delayed
        request = (app.send(data=data, message_id=message_id) if phase == "send" else app.send("11.09.2030"))
        pending = asyncio.create_task(request)
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            await app.send("/admin")
            assert c.UD_ADMIN_TARGET_BROADCAST not in app.app.user_data[ADMIN]
        finally:
            release.set()
            await asyncio.wait_for(pending, timeout=2)
        assert c.UD_ADMIN_TARGET_BROADCAST not in app.app.user_data[ADMIN]
        assert app.state is State.ADMIN_PANEL
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled


@pytest.mark.asyncio
async def test_failed_initial_read_can_be_retried_without_sending(target_ui):
    target_ui.preview.side_effect = audience.BroadcastAudienceError("Synthetic private failure")
    async with target_ui.application() as app:
        await open_recipients(app)
        assert draft(app)["stage"] == "error"
        assert "Synthetic private failure" not in app.output["text"]
        assert not any(value.startswith("target_broadcast:write:") for value in actions(app))
        target_ui.preview.side_effect = None
        target_ui.preview.return_value = audience.BroadcastAudienceSnapshot(TODAY, TODAY, target_ui.state.recipients)
        await app.click("target_broadcast:retry:")
        assert draft(app)["stage"] == "recipients"
        assert target_ui.preview.await_count == 2
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled


@pytest.mark.asyncio
async def test_editing_text_invalidates_previous_confirmation_and_keeps_recipient_scope(target_ui):
    async with target_ui.application() as app:
        old_data, old_message = await prepare_confirmation(app)
        await app.click("target_broadcast:edit:")
        assert draft(app)["stage"] == "message"
        await app.send("Новый синтетический текст")
        new_data, new_message = app.button("target_broadcast:send:")
        assert new_data != old_data
        await app.send(data=old_data, message_id=old_message)
        target_ui.service.create.assert_not_called()
        await app.send(data=new_data, message_id=new_message)
        target_ui.service.create.assert_called_once_with(ADMIN, "Новый синтетический текст", recipient_ids=(101, 202))


@pytest.mark.asyncio
async def test_another_admin_cannot_use_a_real_confirmation_from_this_admin(target_ui):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        await app.send(data=data, message_id=message_id, user_id=1002)
        assert target_ui.preview.await_count == 1
        target_ui.service.create.assert_not_called()
        assert not target_ui.scheduled


@pytest.mark.asyncio
async def test_expired_confirmation_cannot_read_or_send_again(target_ui):
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        draft(app)["expires"] = 0
        await app.send(data=data, message_id=message_id)
        assert target_ui.preview.await_count == 1
        target_ui.service.create.assert_not_called()


@pytest.mark.asyncio
async def test_ambiguous_creation_failure_requires_status_check_not_a_repeat_send(target_ui):
    target_ui.service.create.side_effect = DatabaseOperationError("Synthetic private SQL payload")
    async with target_ui.application() as app:
        data, message_id = await prepare_confirmation(app)
        await app.send(data=data, message_id=message_id)
        assert app.state is State.ADMIN_PANEL
        assert c.UD_ADMIN_TARGET_BROADCAST not in app.app.user_data[ADMIN]
        outputs = "\n".join(call["parameters"].get("text", "") for call in app.request.calls)
        assert "Статус рассылки" in outputs
        assert "Synthetic private SQL payload" not in outputs
        assert not any(value.startswith("target_broadcast:retry:") for value in actions(app))
        await app.send(data=data, message_id=message_id)
        target_ui.service.create.assert_called_once()
        target_ui.service.run.assert_not_called()
        assert not target_ui.scheduled
