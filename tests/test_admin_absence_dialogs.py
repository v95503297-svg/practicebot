"""Offline real PTB routes and temporary SQLite for therapist non-working dates."""

from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import _clone_scenario_database
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler

from appointment_bot import google_calendar_client, therapist_absences, therapist_schedule
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import TherapistAbsence
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.handlers import admin_absence_handlers as handlers, admin_panel_handlers as panel
from appointment_bot.handlers import admin_week_handlers, constants as c, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler, register_update_guards
from appointment_bot.therapist_absences import TherapistAbsenceRejected, TherapistAbsenceService
from test_menu_scenarios import BOT_USER, OfflineTelegramRequest


ADMIN, OTHER = 1001, 2002
TODAY = dt.date(2032, 1, 10)


class FrozenDateTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        instant = DEFAULT_TIMEZONE.localize(dt.datetime.combine(TODAY, dt.time(10)))
        return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)


def event(identifier, *, hour=12, day=TODAY, source="bot", **extra):
    beginning = DEFAULT_TIMEZONE.localize(dt.datetime.combine(day, dt.time(hour)))
    return {"id": identifier, "summary": (f"Alter: {identifier}" if source == "alter"
                                         else f"Клиент записан ({identifier})"),
            "start": {"dateTime": beginning.isoformat()},
            "end": {"dateTime": (beginning + dt.timedelta(hours=1)).isoformat()}, **extra}


class Driver:
    def __init__(self, app, conversation, request, errors):
        self.app, self.conversation, self.request, self.errors = app, conversation, request, errors
        self.sequence = 0

    @property
    def state(self):
        return self.conversation._conversations.get((ADMIN, ADMIN))

    @property
    def output(self):
        return next(call["parameters"] for call in reversed(self.request.calls)
                    if call["method"] in {"sendMessage", "editMessageText"})

    async def send(self, text=None, *, data=None, user_id=ADMIN, chat_id=None,
                   chat_type="private", message_id=1000, edited=False):
        self.sequence += 1
        user = {"id": user_id, "is_bot": False, "first_name": "Synthetic therapist"}
        message = {"message_id": message_id, "date": 1, "from": user,
                   "chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type}}
        payload = {"update_id": self.sequence}
        if data is None:
            message["text"] = text
            if text.startswith("/"):
                message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
            payload["edited_message" if edited else "message"] = message
        else:
            message["from"] = BOT_USER
            payload["callback_query"] = {"id": f"absence-{self.sequence}", "chat_instance": "offline",
                                         "from": user, "data": data, "message": message}
        await self.app.process_update(Update.de_json(payload, self.app.bot))
        assert not self.errors, self.errors
        assert not self.request.unexpected

    def button(self, prefix):
        for call in reversed(self.request.calls):
            for row in call["parameters"].get("reply_markup", {}).get("inline_keyboard", []):
                for button in row:
                    if button.get("callback_data", "").startswith(prefix):
                        return button["callback_data"], call["result"]["message_id"]
        raise AssertionError(f"Missing callback: {prefix}")

    async def click(self, prefix):
        data, message_id = self.button(prefix)
        await self.send(data=data, message_id=message_id)
        return data, message_id


@pytest.fixture
def absence_ui(tmp_path, monkeypatch, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "absence-dialog.sqlite3")
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN])
    monkeypatch.setattr(handlers, "_today", lambda: TODAY)
    monkeypatch.setattr(therapist_absences, "dt", SimpleNamespace(
        datetime=FrozenDateTime, date=dt.date, time=dt.time, timedelta=dt.timedelta,
    ))
    monkeypatch.setattr(admin_week_handlers, "_now", lambda: FrozenDateTime.now(DEFAULT_TIMEZONE))
    events = []
    listing = AsyncMock(side_effect=lambda *args, **kwargs: deepcopy(events))
    monkeypatch.setattr(handlers, "list_events", listing)
    monkeypatch.setattr(therapist_schedule, "list_events", listing)
    forbidden = AsyncMock(side_effect=AssertionError("Unexpected real Calendar access"))
    monkeypatch.setattr(google_calendar_client, "get_valid_token", forbidden)
    service = TherapistAbsenceService(db)
    service.list_absences = Mock(wraps=service.list_absences)
    service.save = AsyncMock(wraps=service.save)
    service.remove = AsyncMock(wraps=service.remove)

    @asynccontextmanager
    async def application():
        request, errors = OfflineTelegramRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=db, absence_service=service)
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

    def saved():
        with db.get_session() as session:
            return [(row.id, row.from_on, row.through_on) for row in
                    session.query(TherapistAbsence).order_by(TherapistAbsence.id).all()]

    try:
        yield SimpleNamespace(application=application, db=db, service=service, saved=saved,
                              events=events, listing=listing)
        forbidden.assert_not_awaited()
    finally:
        db.engine.dispose()


async def first_date(app):
    await app.send(panel.ABSENCES)
    assert app.state is State.ADMIN_ABSENCE
    await app.click("admin_absence:new:")


async def preview(app, *, first="10.01.2032", last="12.01.2032"):
    await first_date(app)
    await app.send(first)
    await app.send(last)
    return app.button("admin_absence:save:")


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [{"user_id": OTHER}, {"chat_type": "group", "chat_id": -123},
                                      {"chat_id": OTHER}])
@pytest.mark.parametrize("callback", [False, True])
async def test_only_private_admin_can_open_or_use_absence_dialog(absence_ui, identity, callback):
    ui = absence_ui
    async with ui.application() as app:
        await app.send(None if callback else panel.ABSENCES,
                       data="admin_absence:new:0000000000000000" if callback else None, **identity)
        ui.service.list_absences.assert_not_called()
        ui.service.save.assert_not_awaited()
        ui.listing.assert_not_awaited()
        assert not ui.saved()


@pytest.mark.asyncio
async def test_preview_is_read_only_then_explicit_confirmation_saves_once(absence_ui):
    ui = absence_ui
    ui.events.extend([event("Synthetic Bot"), event("Synthetic Alter", hour=14, source="alter"),
                      event("Private", summary="Personal note"), event("Free", summary=settings.FREE_SLOT_SUMMARY),
                      event("Cancelled", status="cancelled"), event("Outside", day=TODAY + dt.timedelta(days=8))])
    original = deepcopy(ui.events)
    async with ui.application() as app:
        confirmation, message_id = await preview(app)
        assert not ui.saved()
        ui.service.save.assert_not_awaited()
        assert "Назначено встреч: 2" in app.output["text"]
        assert "Synthetic Bot" in app.output["text"] and "Synthetic Alter" in app.output["text"]
        assert not any(name in app.output["text"] for name in ("Personal note", "Outside", "Cancelled"))
        assert "НЕ отменяются" in app.output["text"] and "не блокирует запись через Alter" in app.output["text"]
        parameters = ui.listing.await_args.args[0]
        assert parameters["timeMin"] == "2032-01-10T00:00:00+03:00"
        assert parameters["timeMax"] == "2032-01-13T00:00:00+03:00"
        assert "description" not in parameters["fields"] and "private" not in parameters["fields"]
        await app.send(data=confirmation, message_id=message_id)
        assert ui.saved() == [(1, "2032-01-10", "2032-01-12")]
        await app.send(data=confirmation, message_id=message_id)
        ui.service.save.assert_awaited_once()
    assert ui.events == original


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["expired", "back", "cancel", "replace", "restart", "other-user"])
async def test_old_confirmation_cannot_save_after_interrupt(absence_ui, interrupt):
    ui = absence_ui
    async with ui.application() as app:
        confirmation, message_id = await preview(app)
        if interrupt == "expired":
            app.app.user_data[ADMIN][c.UD_ADMIN_ABSENCE]["expires"] = 0
        elif interrupt == "back":
            await app.send(data="admin_panel:schedule")
        elif interrupt == "cancel":
            await app.send("/cancel")
        elif interrupt == "replace":
            await app.click("admin_absence:list:")
            await app.click("admin_absence:new:")
        if interrupt != "restart":
            await app.send(data=confirmation, message_id=message_id,
                           user_id=OTHER if interrupt == "other-user" else ADMIN)
        assert not ui.saved()
    if interrupt == "restart":
        async with ui.application() as restarted:
            await restarted.send(data=confirmation, message_id=message_id)
    ui.service.save.assert_not_awaited()
    assert not ui.saved()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["31.02.2032", "29.02.2033", "2032-13-10", "hello", "01.01.0000"])
async def test_invalid_dates_keep_input_stage_without_read_or_write(absence_ui, raw):
    async with absence_ui.application() as app:
        await first_date(app)
        await app.send(raw)
        assert app.state is State.ADMIN_ABSENCE
        assert app.app.user_data[ADMIN][c.UD_ADMIN_ABSENCE]["stage"] == "first"
        assert "существующую дату" in app.output["text"]
        absence_ui.listing.assert_not_awaited()
        absence_ui.service.save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("first,last", [("29.02", "2032-02-29"), ("29.02.2032", "29.02.2032")])
async def test_leap_day_and_current_year_short_date_reach_preview(absence_ui, first, last):
    async with absence_ui.application() as app:
        await preview(app, first=first, last=last)
        draft = app.app.user_data[ADMIN][c.UD_ADMIN_ABSENCE]["preview"]
        assert draft["from_on"] == draft["through_on"] == "2032-02-29"
        assert not absence_ui.saved()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["31.12.9999", "26.12.9999", "01.01.0001"])
async def test_out_of_supported_year_range_is_a_safe_rejection(absence_ui, raw):
    async with absence_ui.application() as app:
        await first_date(app)
        await app.send(raw)
        assert app.state is State.ADMIN_ABSENCE
        absence_ui.listing.assert_not_awaited()
        assert not absence_ui.saved()


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["09.01.2032", "10.01.2033"])
async def test_reverse_or_overlong_period_is_rejected_before_calendar_read(absence_ui, last):
    async with absence_ui.application() as app:
        await first_date(app)
        await app.send("10.01.2032")
        await app.send(last)
        assert app.state is State.ADMIN_ABSENCE
        assert "366" in app.output["text"]
        absence_ui.listing.assert_not_awaited()
        absence_ui.service.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_calendar_failure_does_not_offer_save_as_if_period_were_empty(absence_ui):
    absence_ui.listing.side_effect = CalendarServiceError("Synthetic Calendar failure")
    async with absence_ui.application() as app:
        await first_date(app)
        await app.send("10.01.2032")
        await app.send("12.01.2032")
        assert "Не удалось" in app.output["text"]
        assert "не найдено" not in app.output["text"]
        assert not any(button.get("callback_data", "").startswith("admin_absence:save:")
                       for row in app.output["reply_markup"]["inline_keyboard"] for button in row)
        assert not absence_ui.saved()


@pytest.mark.asyncio
async def test_changed_saved_periods_invalidate_an_earlier_save_preview(absence_ui):
    ui = absence_ui
    async with ui.application() as app:
        confirmation, message_id = await preview(app)
        await ui.service.save(ADMIN, ui.service.preview(ADMIN, "2032-02-10", "2032-02-12"))
        baseline = ui.saved()
        await app.send(data=confirmation, message_id=message_id)
        assert ui.saved() == baseline
        assert "изменились" in app.output["text"]
        await app.send(data=confirmation, message_id=message_id)
        assert ui.saved() == baseline


@pytest.mark.asyncio
async def test_edited_answers_and_commands_never_change_absence_draft(absence_ui):
    async with absence_ui.application() as app:
        await first_date(app)
        original = deepcopy(app.app.user_data[ADMIN][c.UD_ADMIN_ABSENCE])
        for text in ("10.01.2032", "/admin", panel.ABSENCES):
            await app.send(text, edited=True)
            assert app.app.user_data[ADMIN][c.UD_ADMIN_ABSENCE] == original
        absence_ui.listing.assert_not_awaited()
        absence_ui.service.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_ascii_forged_confirmation_is_rejected_without_losing_real_draft(absence_ui):
    async with absence_ui.application() as app:
        confirmation, message_id = await preview(app)
        await app.send(data="admin_absence:save:Я", message_id=message_id)
        assert not absence_ui.saved()
        await app.send(data=confirmation, message_id=message_id)
        assert len(absence_ui.saved()) == 1


@pytest.mark.asyncio
async def test_database_read_error_is_handled_when_opening_the_menu(absence_ui):
    absence_ui.service.list_absences.side_effect = TherapistAbsenceRejected("Не удалось прочитать нерабочие даты.")
    async with absence_ui.application() as app:
        await app.send(panel.ABSENCES)
        assert "Не удалось" in app.output["text"]
        assert app.button("admin_absence:list:")
        absence_ui.listing.assert_not_awaited()


@pytest.mark.asyncio
async def test_removal_requires_second_confirmation_and_preserves_other_periods(absence_ui):
    ui = absence_ui
    await ui.service.save(ADMIN, ui.service.preview(ADMIN, "2032-01-10", "2032-01-12"))
    await ui.service.save(ADMIN, ui.service.preview(ADMIN, "2032-02-10", "2032-02-12"))
    original = ui.saved()
    async with ui.application() as app:
        await app.send(panel.ABSENCES)
        await app.click("admin_absence:view_0:")
        await app.click("admin_absence:remove:")
        assert ui.saved() == original
        ui.service.remove.assert_not_awaited()
        confirmation, message_id = app.button("admin_absence:confirm_remove:")
        await app.send(data=confirmation, message_id=message_id)
        assert len(ui.saved()) == 1 and ui.saved()[0] in original
        remaining = ui.saved()
        await app.send(data=confirmation, message_id=message_id)
        assert ui.saved() == remaining
        ui.service.remove.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["expired", "back", "restart", "database-changed"])
async def test_old_remove_confirmation_cannot_open_dates(absence_ui, interrupt):
    ui = absence_ui
    await ui.service.save(ADMIN, ui.service.preview(ADMIN, "2032-01-10", "2032-01-12"))
    async with ui.application() as app:
        await app.send(panel.ABSENCES)
        await app.click("admin_absence:view_0:")
        await app.click("admin_absence:remove:")
        confirmation, message_id = app.button("admin_absence:confirm_remove:")
        if interrupt == "expired":
            app.app.user_data[ADMIN][c.UD_ADMIN_ABSENCE]["expires"] = 0
        elif interrupt == "back":
            await app.send(data="admin_panel:schedule")
        elif interrupt == "database-changed":
            await ui.service.save(ADMIN, ui.service.preview(ADMIN, "2032-02-10", "2032-02-12"))
        baseline = ui.saved()
        if interrupt != "restart":
            await app.send(data=confirmation, message_id=message_id)
            assert ui.saved() == baseline
    if interrupt == "restart":
        async with ui.application() as restarted:
            await restarted.send(data=confirmation, message_id=message_id)
    assert ui.saved() == baseline


@pytest.mark.asyncio
async def test_large_history_and_affected_meetings_have_bounded_pages(absence_ui):
    ui = absence_ui
    with ui.db.get_session() as session:
        for index in range(20):
            day = TODAY + dt.timedelta(days=index * 2)
            session.add(TherapistAbsence(from_on=day.isoformat(), through_on=day.isoformat(),
                                         created_by=ADMIN, created_at=1))
        session.commit()
    ui.events.extend(event(f"Appointment {index:02} " + "🙂" * 150) for index in range(20))
    async with ui.application() as app:
        await app.send(panel.ABSENCES)
        assert "Страница 1 из 4" in app.output["text"]
        await app.click("admin_absence:page_1:")
        assert "Страница 2 из 4" in app.output["text"]
        await app.click("admin_absence:page_0:")
        await app.click("admin_absence:view_0:")
        names = set()
        for page in range(4):
            text = app.output["text"]
            assert len(text.encode("utf-16-le")) // 2 < 4096
            names.update(index for index in range(20) if f"Appointment {index:02}" in text)
            for row in app.output["reply_markup"]["inline_keyboard"]:
                assert all(len(button.get("callback_data", "").encode()) <= 64 for button in row)
            if page != 3:
                await app.click(f"admin_absence:meetings_{page + 1}:")
        assert names == set(range(20))
        assert len(ui.saved()) == 20


@pytest.mark.asyncio
async def test_weekly_real_main_routes_keep_reply_keyboard_and_navigation(absence_ui):
    ui = absence_ui
    ui.events.extend([event("Week Bot"), event("Week Alter", source="alter", hour=15)])
    async with ui.application() as app:
        await app.send(panel.WEEK)
        assert app.state is State.ADMIN_PANEL
        assert "Week Bot" in app.output["text"] and "Week Alter" in app.output["text"]
        assert any(call["parameters"].get("reply_markup") == panel.workspace_keyboard().to_dict()
                   for call in app.request.calls)
        old, old_message = await app.click("admin_week:next:")
        assert ui.listing.await_count == 2
        await app.send(data=old, message_id=old_message)
        assert ui.listing.await_count == 2
        await app.click("admin_week:current:")
        await app.click("admin_week:back:")
        assert c.UD_ADMIN_WEEK not in app.app.user_data[ADMIN]
        assert app.output["reply_markup"] == panel.panel_keyboard("schedule").to_dict()
        assert not ui.saved()


@pytest.mark.asyncio
async def test_old_week_callback_does_not_hijack_absence_date_input(absence_ui):
    async with absence_ui.application() as app:
        await app.send(panel.WEEK)
        old, message_id = app.button("admin_week:next:")
        await first_date(app)
        await app.send(data=old, message_id=message_id)
        # A generic expired-button recovery may leave this dialog, but must not
        # execute a fresh Calendar read or recover an old weekly view.
        assert c.UD_ADMIN_WEEK not in app.app.user_data[ADMIN]
        assert absence_ui.listing.await_count == 1
        assert not absence_ui.saved()


@pytest.mark.asyncio
async def test_absence_steps_offer_local_back_instead_of_repeating_schedule(absence_ui):
    def actions(app):
        return [button.get("callback_data", "") for row in app.output["reply_markup"]["inline_keyboard"] for button in row]

    async with absence_ui.application() as app:
        await app.send(panel.ABSENCES)
        assert "admin_panel:schedule" in actions(app)
        await app.click("admin_absence:new:")
        assert "admin_panel:schedule" not in actions(app)
        assert any(action.startswith("admin_absence:list:") for action in actions(app))
        await app.send("10.01.2032")
        assert "admin_panel:schedule" not in actions(app)
        await app.send("12.01.2032")
        assert "admin_panel:schedule" not in actions(app)
        confirm, message_id = app.button("admin_absence:save:")
        await app.click("admin_absence:list:")
        assert "admin_panel:schedule" in actions(app)
        await app.send(data=confirm, message_id=message_id)
        assert not absence_ui.saved()
        absence_ui.service.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_back_from_opening_dates_returns_to_period_and_consumes_confirmation(absence_ui):
    ui = absence_ui
    await ui.service.save(ADMIN, ui.service.preview(ADMIN, "2032-01-10", "2032-01-12"))
    original = ui.saved()
    async with ui.application() as app:
        await app.send(panel.ABSENCES)
        await app.click("admin_absence:view_0:")
        await app.click("admin_absence:remove:")
        confirmation, message_id = app.button("admin_absence:confirm_remove:")
        controls = [button.get("callback_data", "") for row in app.output["reply_markup"]["inline_keyboard"] for button in row]
        assert "admin_panel:schedule" not in controls
        assert not any(value.startswith("admin_absence:list:") for value in controls)
        await app.click("admin_absence:refresh:")
        draft = app.app.user_data[ADMIN][c.UD_ADMIN_ABSENCE]
        assert draft["stage"] == "review" and draft["confirmed"] is True
        assert draft["preview"]["from_on"] == "2032-01-10"
        await app.send(data=confirmation, message_id=message_id)
        ui.service.remove.assert_not_awaited()
        assert ui.saved() == original
