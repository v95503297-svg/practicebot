"""Real offline PTB routing for therapist notification settings; no live sends."""

from contextlib import asynccontextmanager
import asyncio
from copy import deepcopy
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import _clone_scenario_database
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import google_calendar_client
from appointment_bot.config import settings
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.handlers import admin_digest_handlers as handlers, admin_panel_handlers as panel
from appointment_bot.handlers import constants as c, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler, register_update_guards
from appointment_bot.repositories import DatabaseOperationError
from test_admin_absence_dialogs import ADMIN, OTHER, Driver
from test_menu_scenarios import OfflineTelegramRequest

OTHER_ADMIN = 1002


@dataclass(frozen=True)
class Preference:
    kind: str
    enabled: bool = False
    minute: int = 540
    weekday: int = 0
    month_day: int = 0
    version: str | None = None
    last_period: str | None = None


class OfflinePreferences:
    """UI service double with a real compare-and-swap guard, independently tested service elsewhere."""

    def __init__(self):
        self.values = {}
        self.list_preferences = Mock(side_effect=self._list)
        self.get_preference = Mock(side_effect=self._get)
        self.update_preference = Mock(side_effect=self._update)
        self.preview = AsyncMock(return_value=["Синтетический обзор, страница 1", "Синтетический обзор, страница 2"])

    def _get(self, admin, kind):
        defaults = {"day": (540, 0), "week_plan": (1080, 6), "week_result": (1260, 6), "month_result": (1260, 0)}
        minute, weekday = defaults[kind]
        return self.values.get((admin, kind), Preference(kind, minute=minute, weekday=weekday))

    def _list(self, admin):
        return [self._get(admin, kind) for kind in handlers.KINDS]

    def _update(self, admin, kind, *, expected_version, **values):
        old = self._get(admin, kind)
        if expected_version != old.version:
            raise ValueError("Synthetic conflicting version")
        updated = replace(old, **values, version=str(int(old.version or "0") + 1))
        self.values[(admin, kind)] = updated
        return updated


@pytest.fixture
def digest_ui(tmp_path, monkeypatch, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "digest-dialog.sqlite3")
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN, OTHER_ADMIN])
    forbidden = AsyncMock(side_effect=AssertionError("Unexpected real Calendar access"))
    monkeypatch.setattr(google_calendar_client, "get_valid_token", forbidden)
    service = OfflinePreferences()

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=db, therapist_digests=service)
        conversation = build_conversation_handler()
        register_update_guards(app, db)
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))

        async def on_error(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(on_error)
        async with app:
            yield Driver(app, conversation, request, errors)
        assert not errors
        assert not request.unexpected

    try:
        yield SimpleNamespace(application=application, db=db, service=service)
        forbidden.assert_not_awaited()
    finally:
        db.engine.dispose()


async def open_kind(app, kind="day"):
    await app.send(panel.DIGESTS)
    assert app.state is State.ADMIN_DIGEST
    await app.click(f"admin_digest:view_{kind}:")


def actions(app):
    return [button.get("callback_data", "") for row in app.output["reply_markup"]["inline_keyboard"] for button in row]


@pytest.mark.asyncio
async def test_overview_is_private_four_disabled_types_with_one_local_return(digest_ui):
    async with digest_ui.application() as app:
        await app.send(panel.DIGESTS)
        assert app.state is State.ADMIN_DIGEST
        assert len(actions(app)) == 5
        assert actions(app)[-1] == "admin_panel:schedule"
        assert len([value for value in actions(app) if value.startswith("admin_digest:view_")]) == 4
        assert "МСК" in app.output["text"] and "Пропущенные обзоры не накапливаются" in app.output["text"]
        assert all("выкл" in row[0]["text"] for row in app.output["reply_markup"]["inline_keyboard"][:-1])
        assert app.output["protect_content"] is True
        assert any(call["parameters"].get("reply_markup") == panel.workspace_keyboard().to_dict()
                   for call in app.request.calls)
        digest_ui.service.update_preference.assert_not_called()
        digest_ui.service.preview.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"user_id": OTHER}, {"chat_type": "group", "chat_id": -123}, {"chat_id": OTHER}])
@pytest.mark.parametrize("callback", [False, True])
async def test_every_entry_requires_private_admin(digest_ui, identity, callback):
    async with digest_ui.application() as app:
        await app.send(None if callback else panel.DIGESTS,
                       data="admin_digest:toggle:0000000000000000" if callback else None, **identity)
        digest_ui.service.list_preferences.assert_not_called()
        digest_ui.service.get_preference.assert_not_called()
        digest_ui.service.update_preference.assert_not_called()
        digest_ui.service.preview.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(handlers.KINDS))
async def test_each_type_can_be_enabled_and_disabled_only_once_per_button(digest_ui, kind):
    service = digest_ui.service
    async with digest_ui.application() as app:
        await open_kind(app, kind)
        toggle, message_id = app.button("admin_digest:toggle:")
        await app.send(data=toggle, message_id=message_id)
        assert service._get(ADMIN, kind).enabled is True
        assert "✅ Настройки сохранены" in app.output["text"]
        await app.send(data=toggle, message_id=message_id)
        service.update_preference.assert_called_once()
        await app.click("admin_digest:toggle:")
        assert service._get(ADMIN, kind).enabled is False
        assert service.update_preference.call_count == 2
        assert service._get(OTHER_ADMIN, kind).enabled is False
        assert "admin_panel:schedule" not in actions(app)
        assert actions(app)[-1].startswith("admin_digest:overview:")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,expected", [("9:00", 540), ("09:00", 540), (" 21:30 ", 1290), ("0:00", 0), ("23:59", 1439)])
async def test_time_input_accepts_short_hours_and_preserves_enabled_state(digest_ui, raw, expected):
    async with digest_ui.application() as app:
        await open_kind(app)
        await app.click("admin_digest:time:")
        await app.send(raw)
        saved = digest_ui.service._get(ADMIN, "day")
        assert saved.minute == expected
        assert saved.enabled is False
        assert digest_ui.service.update_preference.call_args.kwargs["expected_version"] is None
        assert c.UD_ADMIN_DIGEST in app.app.user_data[ADMIN]
        assert app.app.user_data[ADMIN][c.UD_ADMIN_DIGEST]["stage"] == "detail"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["24:00", "9:60", "9:0", "-1:00", "۹:۰۰", "hello", "12:30:00", "9 : 00"])
async def test_invalid_time_keeps_input_without_saving(digest_ui, raw):
    async with digest_ui.application() as app:
        await open_kind(app)
        await app.click("admin_digest:time:")
        await app.send(raw)
        assert app.app.user_data[ADMIN][c.UD_ADMIN_DIGEST]["stage"] == "time"
        assert "от 0:00 до 23:59" in app.output["text"]
        digest_ui.service.update_preference.assert_not_called()


@pytest.mark.asyncio
async def test_time_presets_are_version_bound_and_do_not_toggle(digest_ui):
    async with digest_ui.application() as app:
        await open_kind(app, "week_plan")
        await app.click("admin_digest:time:")
        await app.click("admin_digest:minute_480:")
        assert digest_ui.service._get(ADMIN, "week_plan").minute == 480
        assert digest_ui.service._get(ADMIN, "week_plan").enabled is False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["week_plan", "week_result"])
@pytest.mark.parametrize("weekday", range(7))
async def test_weekly_days_can_each_be_selected_and_keep_time(digest_ui, kind, weekday):
    async with digest_ui.application() as app:
        await open_kind(app, kind)
        before = digest_ui.service._get(ADMIN, kind)
        await app.click("admin_digest:weekday:")
        assert "понедельник" in app.output["text"].lower()
        await app.click(f"admin_digest:weekday_{weekday}:")
        saved = digest_ui.service._get(ADMIN, kind)
        assert saved.weekday == weekday and saved.minute == before.minute
        assert saved.enabled is False


@pytest.mark.asyncio
@pytest.mark.parametrize("month_day", [0, 1])
async def test_monthly_last_or_first_day_is_explicit(digest_ui, month_day):
    async with digest_ui.application() as app:
        await open_kind(app, "month_result")
        await app.click("admin_digest:monthday:")
        assert "весь предыдущий месяц завершён" in app.output["text"]
        await app.click(f"admin_digest:monthday_{month_day}:")
        saved = digest_ui.service._get(ADMIN, "month_result")
        assert saved.month_day == month_day and saved.minute == 1260
        assert saved.enabled is False


@pytest.mark.asyncio
async def test_preview_is_paginated_read_only_and_keeps_disabled(digest_ui):
    async with digest_ui.application() as app:
        await open_kind(app, "week_plan")
        await app.click("admin_digest:preview:")
        assert app.output["text"].endswith("страница 1")
        assert app.output.get("parse_mode") is None
        assert "admin_panel:schedule" not in actions(app)
        await app.click("admin_digest:next:")
        assert app.output["text"].endswith("страница 2")
        await app.click("admin_digest:prev:")
        assert app.output["text"].endswith("страница 1")
        await app.click("admin_digest:detail:")
        assert "Выключено" in app.output["text"]
        digest_ui.service.preview.assert_awaited_once_with(ADMIN, "week_plan")
        digest_ui.service.update_preference.assert_not_called()
        assert not digest_ui.service.values


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["expired", "back", "cancel", "admin", "another_kind", "restart", "actor", "legacy_close"])
async def test_old_control_cannot_mutate_after_leaving_or_changing_actor(digest_ui, interrupt):
    async with digest_ui.application() as app:
        await open_kind(app)
        data, message_id = app.button("admin_digest:toggle:")
        if interrupt == "expired":
            app.app.user_data[ADMIN][c.UD_ADMIN_DIGEST]["expires"] = 0
        elif interrupt == "back":
            await app.send(data="admin_panel:schedule")
        elif interrupt == "cancel":
            await app.send("/cancel")
        elif interrupt == "admin":
            await app.send("/admin")
        elif interrupt == "another_kind":
            await app.click("admin_digest:overview:")
            await app.click("admin_digest:view_week_plan:")
        elif interrupt == "legacy_close":
            await app.send(data="admin_clients:close")
        elif interrupt == "actor":
            app.app.user_data[OTHER_ADMIN][c.UD_ADMIN_DIGEST] = deepcopy(app.app.user_data[ADMIN][c.UD_ADMIN_DIGEST])
        if interrupt != "restart":
            await app.send(data=data, message_id=message_id, user_id=OTHER_ADMIN if interrupt == "actor" else ADMIN)
    if interrupt == "restart":
        async with digest_ui.application() as app:
            await app.send(data=data, message_id=message_id)
    digest_ui.service.update_preference.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["toggle", "preset", "text", "weekday", "monthday"])
async def test_parallel_preference_change_is_not_overwritten_by_old_view(digest_ui, method):
    kind = "month_result" if method == "monthday" else "week_plan"
    async with digest_ui.application() as app:
        await open_kind(app, kind)
        if method in {"preset", "text"}:
            await app.click("admin_digest:time:")
        elif method in {"weekday", "monthday"}:
            await app.click(f"admin_digest:{method}:")
        changed = digest_ui.service._update(ADMIN, kind, expected_version=None, enabled=True)
        if method == "text":
            await app.send("12:30")
        else:
            action = {"toggle": "toggle", "preset": "minute_480", "weekday": "weekday_1", "monthday": "monthday_1"}[method]
            await app.click(f"admin_digest:{action}:")
        assert digest_ui.service._get(ADMIN, kind) == changed
        assert "Настройки изменились" in app.output["text"]


@pytest.mark.asyncio
async def test_edited_text_and_menu_messages_do_not_change_draft(digest_ui):
    async with digest_ui.application() as app:
        await open_kind(app)
        await app.click("admin_digest:time:")
        before = deepcopy(app.app.user_data[ADMIN][c.UD_ADMIN_DIGEST])
        for text in ("21:30", "/admin", panel.DIGESTS):
            await app.send(text, edited=True)
            assert app.app.user_data[ADMIN][c.UD_ADMIN_DIGEST] == before
        digest_ui.service.update_preference.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["admin_digest:toggle:Я", "admin_digest:toggle:0000000000000000", "admin_digest:unknown:", "admin_digest:"])
async def test_forged_callback_does_not_consume_legitimate_control(digest_ui, payload):
    async with digest_ui.application() as app:
        await open_kind(app)
        data, message_id = app.button("admin_digest:toggle:")
        if payload.endswith("unknown:"):
            payload += data.rsplit(":", 1)[1]
        await app.send(data=payload, message_id=message_id)
        digest_ui.service.update_preference.assert_not_called()
        await app.send(data=data, message_id=message_id)
        digest_ui.service.update_preference.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,error", [("list", DatabaseOperationError("SECRET")), ("save", DatabaseOperationError("SECRET")),
                                           ("preview", CalendarServiceError("SECRET"))])
async def test_service_failures_are_safe_without_raw_error_or_false_success(digest_ui, operation, error, caplog):
    async with digest_ui.application() as app:
        if operation == "list":
            digest_ui.service.list_preferences.side_effect = error
            await app.send(panel.DIGESTS)
        else:
            await open_kind(app)
            if operation == "save":
                digest_ui.service.update_preference.side_effect = error
                await app.click("admin_digest:toggle:")
            else:
                digest_ui.service.preview.side_effect = error
                await app.click("admin_digest:preview:")
        assert "Не удалось" in app.output["text"]
        assert "SECRET" not in app.output["text"] and "SECRET" not in caplog.text
        assert "сохранены" not in app.output["text"] and not digest_ui.service.values
        assert actions(app)[-1].startswith("admin_digest:overview:")


@pytest.mark.asyncio
async def test_time_control_consumed_before_awaiting_telegram(digest_ui, monkeypatch):
    async with digest_ui.application() as app:
        await open_kind(app)
        callback, message_id = app.button("admin_digest:toggle:")
        original = app.request.do_request

        async def request(url, method, request_data=None, **kwargs):
            if url.endswith("/answerCallbackQuery"):
                assert "token" not in app.app.user_data[ADMIN][c.UD_ADMIN_DIGEST]
            return await original(url, method, request_data, **kwargs)

        monkeypatch.setattr(app.request, "do_request", request)
        await app.send(data=callback, message_id=message_id)
        digest_ui.service.update_preference.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["menu", "other_kind", "revoked"])
@pytest.mark.parametrize("failure", [False, True])
async def test_slow_preview_cannot_restore_abandoned_dialog_or_reveal_data_after_revocation(
        digest_ui, monkeypatch, interrupt, failure):
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_preview(*_args):
        entered.set()
        await release.wait()
        if failure:
            raise CalendarServiceError("PRIVATE_FAILURE")
        return ["PRIVATE_PREVIEW_AFTER_EXIT"]

    digest_ui.service.preview.side_effect = delayed_preview
    async with digest_ui.application() as app:
        await open_kind(app)
        task = asyncio.create_task(app.click("admin_digest:preview:"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        if interrupt == "menu":
            await app.send("/admin")
        elif interrupt == "other_kind":
            await open_kind(app, "week_result")
        else:
            monkeypatch.setattr(settings, "ADMIN_IDS", [])
        expected = deepcopy(app.app.user_data[ADMIN].get(c.UD_ADMIN_DIGEST))
        marker = len(app.request.calls)
        release.set()
        await asyncio.wait_for(task, timeout=5)
        assert app.app.user_data[ADMIN].get(c.UD_ADMIN_DIGEST) == expected
        later = app.request.calls[marker:]
        assert not any("PRIVATE_" in call["parameters"].get("text", "") for call in later)
        assert not any(call["method"] in {"sendMessage", "editMessageText"} for call in later)
        digest_ui.service.update_preference.assert_not_called()
