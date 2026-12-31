"""Optional reasons through actual PTB routes, with synthetic Calendar and SQLite."""

from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import seed_completed_meeting
from telegram import Update

from appointment_bot import texts
from appointment_bot.config import settings
from appointment_bot.database_models import NotificationOutbox
from appointment_bot.handlers import cancellation_handlers, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import RecurringBookingRepository, RecurringBookingSkipRepository
from appointment_bot.rescheduling import owned
from appointment_bot.services import BookingService
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


@pytest.fixture
def reason_ui(pause_ui, monkeypatch):
    # Exercise the durable production path as well as PTB routing. The shared
    # pause fixture intentionally uses a lightweight service without an outbox.
    pause_ui.scenario.booking = BookingService(db=pause_ui.scenario.db)

    @asynccontextmanager
    async def application():
        originals = {name: value for name, value in vars(cancellation_handlers).items() if inspect.isfunction(value)}
        async with pause_ui.application() as app:
            container = app.app.bot_data["di_container"]
            notifications = NotificationService(pause_ui.scenario.db)
            pause_ui.scenario.booking.notifications = notifications
            container.booking_service.override(pause_ui.scenario.booking)
            app.app.bot_data["notifications"] = notifications
            container.wire(modules=[cancellation_handlers])
            single = AsyncMock(wraps=app.scheduler.cancel_appointment)
            bulk = AsyncMock(wraps=pause_ui.scenario.booking.cancel_appointments)
            monkeypatch.setattr(app.scheduler, "cancel_appointment", single)
            monkeypatch.setattr(pause_ui.scenario.booking, "cancel_appointments", bulk)
            app.single, app.bulk = single, bulk

            def current_button(prefix):
                for call in reversed(app.request.calls):
                    keyboard = call["parameters"].get("reply_markup", {}).get("inline_keyboard")
                    if keyboard is not None:
                        for row in keyboard:
                            for item in row:
                                if item.get("callback_data", "").startswith(prefix):
                                    return item["callback_data"]
                        break  # Never accidentally select an obsolete rendered keyboard.
                raise AssertionError(f"Missing current callback: {prefix}")

            app.button = current_button
            try:
                yield app
            finally:
                container.unwire()
                for name, function in originals.items():
                    setattr(cancellation_handlers, name, function)
    return SimpleNamespace(scenario=pause_ui.scenario, application=application)


async def seed(ui, *, recurring=True):
    seed_completed_meeting(ui.scenario)
    scenario = ui.scenario
    first = scenario.calendar.add_slot("first-session", days=2)
    second = scenario.calendar.add_slot("second-session", days=9)
    first_date = dt.datetime.fromisoformat(first["start"]["dateTime"]).date()
    rule_id = None
    if recurring:
        with scenario.db.get_session() as session:
            rule = RecurringBookingRepository(session).create_or_update(101, first_date.weekday(), "12:00")
            rule_id = rule.id
    for event in (first, second):
        await scenario.booking.book_appointment(
            101, "Synthetic client", None, scenario.calendar.slot(event), recurring_subscription_id=rule_id,
        )
    scenario.calendar.writes.clear()
    return rule_id, first_date


async def preview(app, scope="single", *, reasons=False):
    await app.send(texts.CANCEL_SESSION_TEXT)
    assert app.state() is State.CANCEL_DATE
    await app.send(data=app.button("select_cancel:" if scope == "single" else "cancel_all:request"))
    assert app.state() is (State.CONFIRMING_CANCELLATION if scope == "single" else State.CANCEL_DATE)
    confirm = confirmation(app, scope)
    if reasons:
        await app.send(data=app.button("cancel_reason:options:"))
    return confirm


def confirmation(app, scope):
    return app.button("cancel_one:confirm:" if scope == "single" else "cancel_all:confirm:")


def text_rendered(app):
    return "\n".join(call["parameters"].get("text", "") for call in app.request.calls)


def current_buttons(app):
    for call in reversed(app.request.calls):
        keyboard = call["parameters"].get("reply_markup", {}).get("inline_keyboard")
        if keyboard is not None:
            return [button for row in keyboard for button in row]
    raise AssertionError("Missing current inline keyboard")


def assert_draft_cleared(app):
    assert c.UD_CANCEL_REASON_DRAFT not in app.app.user_data[101]
    assert c.UD_CANCEL_REASON_TOKEN not in app.app.user_data[101]


async def assert_delivered_reason(ui, app, reason, count):
    """Read the persisted operation and the actual PTB transport payload."""
    # In a therapist self-test, the first client confirmation can hold the next
    # administrator message in recipient order until the handler acknowledges
    # it. The regular delivery pass must then send the remaining saved message.
    await app.app.bot_data["notifications"].deliver(app.app.bot)
    with ui.scenario.db.get_session() as session:
        notices = session.query(NotificationOutbox).filter(
            NotificationOutbox.key.like("cancellation:admin:%"),
        ).all()
        assert len(notices) == count
        assert all(notice.recipient_id == settings.NOTIFY_USER_ID for notice in notices)
        assert all(notice.status == "sent" for notice in notices)
        suffix = f"Причина отмены (со слов клиента): {reason}" if reason else "Причина не указана."
        assert all(notice.text.endswith(suffix) for notice in notices)
        delivered = [call["parameters"]["text"] for call in app.request.calls
                     if call["method"] == "sendMessage"
                     and str(call["parameters"].get("chat_id")) == str(settings.NOTIFY_USER_ID)
                     and call["parameters"].get("text", "").startswith("❌ Клиент")]
        assert sorted(delivered) == sorted(notice.text for notice in notices)
        clients = session.query(NotificationOutbox).filter(
            NotificationOutbox.key.like("cancellation:client:%"),
        ).all()
        assert len(clients) == count
        assert all(notice.status == "sent" for notice in clients)
        assert all("Причина" not in notice.text for notice in clients)
        if reason:
            assert all(reason not in notice.text for notice in clients)


def notification_recipient(monkeypatch, self_account):
    if self_account:
        # The therapist can use the client flow for a self-test. Distinct outbox
        # keys must preserve the reason even when both recipients are the same.
        monkeypatch.setattr(settings, "NOTIFY_USER_ID", 101)
        monkeypatch.setattr(settings, "ADMIN_IDS", [101])


@pytest.mark.asyncio
async def test_editing_old_message_is_not_a_new_cancellation_reason():
    edited = SimpleNamespace(text="Новая редакция старого текста", reply_text=AsyncMock())
    update = SimpleNamespace(message=None, edited_message=edited, callback_query=None,
                             effective_chat=SimpleNamespace(id=101, type="private"),
                             effective_user=SimpleNamespace(id=101))
    context = SimpleNamespace(user_data={c.UD_NAME: "Synthetic", c.UD_CANCEL_REASON_DRAFT: {
        "scope": "single", "reason": None, "custom": True,
    }})
    before = deepcopy(context.user_data)
    assert await cancellation_handlers.handle_cancel_reason_text(update, context) is State.CANCELLATION_REASON
    assert context.user_data == before
    edited.reply_text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
@pytest.mark.parametrize("recurring", [False, True])
@pytest.mark.parametrize("self_account", [False, True])
@pytest.mark.parametrize("option,reason", [
    ("sick", "заболел"), ("vacation", "отпуск"),
    ("finish", "решил закончить сотрудничество с терапевтом"),
])
async def test_preset_reason_is_preview_only_then_reaches_backend_once(
        reason_ui, monkeypatch, scope, recurring, self_account, option, reason):
    ui = reason_ui
    notification_recipient(monkeypatch, self_account)
    rule_id, date = await seed(ui, recurring=recurring)
    before = deepcopy(ui.scenario.calendar.events)
    async with ui.application() as app:
        previous_confirm = await preview(app, scope, reasons=True)
        reason_callback = app.button(f"cancel_reason:{option}:")
        await app.send(data=reason_callback)
        draft = app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]
        assert draft == {"scope": scope, "reason": reason, "custom": False}
        assert reason in text_rendered(app)
        assert ui.scenario.calendar.events == before
        assert not ui.scenario.calendar.writes
        app.single.assert_not_awaited()
        app.bulk.assert_not_awaited()
        current_confirm = confirmation(app, scope)
        assert current_confirm != previous_confirm
        assert app.button("cancel_reason:options:").rsplit(":", 1)[1] != reason_callback.rsplit(":", 1)[1]

        await app.send(data=current_confirm)
        method = app.single if scope == "single" else app.bulk
        method.assert_awaited_once()
        assert method.await_args.kwargs["cancellation_reason"] == reason
        await assert_delivered_reason(ui, app, reason, 1 if scope == "single" else 2)
        assert len(ui.scenario.calendar.writes) == (1 if scope == "single" else 2)
        assert_draft_cleared(app)
        await app.send(data=current_confirm)
        method.assert_awaited_once()
        assert len(ui.scenario.calendar.writes) == (1 if scope == "single" else 2)
        with ui.scenario.db.get_session() as session:
            rule = RecurringBookingRepository(session).get_by_chat_id(101)
            if scope == "single" and recurring:
                assert rule.id == rule_id
                skips = RecurringBookingSkipRepository(session).get_dates(rule_id, date.isoformat(), date.isoformat())
                assert skips == {date.isoformat()}
                assert owned(ui.scenario.calendar.events["second-session"], 101)
            else:
                assert rule is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
@pytest.mark.parametrize("recurring", [False, True])
@pytest.mark.parametrize("self_account", [False, True])
async def test_custom_reason_is_normalized_and_does_not_cancel_without_final_confirmation(
        reason_ui, monkeypatch, scope, recurring, self_account):
    ui = reason_ui
    notification_recipient(monkeypatch, self_account)
    await seed(ui, recurring=recurring)
    async with ui.application() as app:
        old_confirm = await preview(app, scope, reasons=True)
        await app.send(data=app.button("cancel_reason:custom:"))
        assert app.state() is State.CANCELLATION_REASON
        await app.send("  Уезжаю\n на\tнеделю.  ")
        assert app.state() is (State.CONFIRMING_CANCELLATION if scope == "single" else State.CANCEL_DATE)
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]["reason"] == "Уезжаю на неделю."
        assert not ui.scenario.calendar.writes
        current_confirm = confirmation(app, scope)
        assert current_confirm != old_confirm
        await app.send(data=current_confirm)
        method = app.single if scope == "single" else app.bulk
        assert method.await_args.kwargs["cancellation_reason"] == "Уезжаю на неделю."
        await assert_delivered_reason(ui, app, "Уезжаю на неделю.", 1 if scope == "single" else 2)
        assert_draft_cleared(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
async def test_skipping_custom_reason_clears_previous_choice_but_still_requires_confirmation(reason_ui, scope):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        await preview(app, scope, reasons=True)
        await app.send(data=app.button("cancel_reason:sick:"))
        await app.send(data=app.button("cancel_reason:options:"))
        await app.send(data=app.button("cancel_reason:custom:"))
        assert app.state() is State.CANCELLATION_REASON
        await app.send(data=app.button("cancel_reason:skip:"))
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]["reason"] is None
        assert not ui.scenario.calendar.writes
        await app.send(data=confirmation(app, scope))
        method = app.single if scope == "single" else app.bulk
        method.assert_awaited_once()
        assert "cancellation_reason" not in method.await_args.kwargs
        await assert_delivered_reason(ui, app, None, 1 if scope == "single" else 2)
        assert_draft_cleared(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
@pytest.mark.parametrize("recurring", [False, True])
@pytest.mark.parametrize("self_account", [False, True])
async def test_reason_can_be_omitted_entirely(reason_ui, monkeypatch, scope, recurring, self_account):
    ui = reason_ui
    notification_recipient(monkeypatch, self_account)
    await seed(ui, recurring=recurring)
    async with ui.application() as app:
        await app.send(data=await preview(app, scope))
        method = app.single if scope == "single" else app.bulk
        method.assert_awaited_once()
        assert "cancellation_reason" not in method.await_args.kwargs
        await assert_delivered_reason(ui, app, None, 1 if scope == "single" else 2)
        assert_draft_cleared(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
@pytest.mark.parametrize("has_reason", [False, True])
async def test_compact_confirmation_returns_to_my_appointments_without_cancelling(reason_ui, scope, has_reason):
    ui = reason_ui
    rule_id, _ = await seed(ui)
    before = deepcopy(ui.scenario.calendar.events)
    async with ui.application() as app:
        await preview(app, scope, reasons=has_reason)
        if has_reason:
            await app.send(data=app.button("cancel_reason:sick:"))
        confirm = confirmation(app, scope)
        options = app.button("cancel_reason:options:")
        back = app.button("cancel_one:back:" if scope == "single" else "cancel_all:cancel:")
        buttons = current_buttons(app)
        assert len(buttons) == 3
        assert {button["callback_data"] for button in buttons} == {options, confirm, back}
        reason_label = next(button["text"] for button in buttons if button["callback_data"] == options)
        assert ("Изменить причину" if has_reason else "Указать причину") in reason_label
        confirm_label = next(button["text"] for button in buttons if button["callback_data"] == confirm)
        assert "Отменить" in confirm_label and "Пропустить" not in confirm_label
        assert not any("оставить" in button["text"].casefold() for button in buttons)

        await app.send(data=back)
        assert app.state() is State.VIEWING_APPOINTMENTS
        assert_draft_cleared(app)
        for key in (c.UD_CANCEL_PREVIEW, c.UD_CANCEL_CONFIRM_TOKEN, c.UD_CANCEL_ALL_TOKEN,
                    c.UD_CANCELLATION_DETAILS, c.UD_APPOINTMENT_CANCEL_TOKEN):
            assert key not in app.app.user_data[101]
        assert app.button("appointment:open:")
        assert app.button("my_appointments:menu:")
        await app.send(data=confirm)
        await app.send(data=options)
        assert ui.scenario.calendar.events == before
        assert not ui.scenario.calendar.writes
        app.single.assert_not_awaited()
        app.bulk.assert_not_awaited()
        with ui.scenario.db.get_session() as session:
            assert RecurringBookingRepository(session).get_by_chat_id(101).id == rule_id


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
@pytest.mark.parametrize("custom_back", [False, True])
async def test_reason_options_and_review_preserve_previous_choice_without_cancelling(reason_ui, scope, custom_back):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        await preview(app, scope, reasons=True)
        await app.send(data=app.button("cancel_reason:sick:"))
        old_confirm = confirmation(app, scope)
        await app.send(data=app.button("cancel_reason:options:"))
        assert app.state() is (State.CONFIRMING_CANCELLATION if scope == "single" else State.CANCEL_DATE)
        if custom_back:
            await app.send(data=app.button("cancel_reason:custom:"))
            assert app.state() is State.CANCELLATION_REASON
            assert {button["callback_data"].split(":")[1] for button in current_buttons(app)} == {
                "skip", "options",
            }
            await app.send(data=app.button("cancel_reason:options:"))
        buttons = current_buttons(app)
        assert len(buttons) == 6
        assert {button["callback_data"].split(":")[1] for button in buttons} == {
            *texts.CANCELLATION_REASON_OPTIONS, "custom", "skip", "review",
        }
        assert all(button["callback_data"].startswith("cancel_reason:") for button in buttons)
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]["reason"] == "заболел"
        assert c.UD_CANCEL_CONFIRM_TOKEN not in app.app.user_data[101]
        assert c.UD_CANCEL_ALL_TOKEN not in app.app.user_data[101]

        await app.send(data=app.button("cancel_reason:review:"))
        assert app.state() is (State.CONFIRMING_CANCELLATION if scope == "single" else State.CANCEL_DATE)
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT] == {
            "scope": scope, "reason": "заболел", "custom": False,
        }
        assert confirmation(app, scope) != old_confirm
        assert not ui.scenario.calendar.writes
        app.single.assert_not_awaited()
        app.bulk.assert_not_awaited()
        await app.send(data=confirmation(app, scope))
        method = app.single if scope == "single" else app.bulk
        method.assert_awaited_once()
        assert method.await_args.kwargs["cancellation_reason"] == "заболел"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
@pytest.mark.parametrize("replay", ["old-confirm", "old-reason", "forged-reason"])
async def test_stale_or_forged_callbacks_never_apply_a_changed_reason(reason_ui, scope, replay):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        old_confirm = await preview(app, scope, reasons=True)
        old_reason = app.button("cancel_reason:sick:")
        await app.send(data=old_reason)
        callback = {"old-confirm": old_confirm, "old-reason": old_reason,
                    "forged-reason": "cancel_reason:vacation:00000000"}[replay]
        await app.send(data=callback)
        app.single.assert_not_awaited()
        app.bulk.assert_not_awaited()
        assert not ui.scenario.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["   \n\t ", "я" * 501])
async def test_invalid_custom_reason_keeps_input_open_and_does_not_change_calendar(reason_ui, value):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        await preview(app, reasons=True)
        await app.send(data=app.button("cancel_reason:custom:"))
        await app.send(value)
        assert app.state() is State.CANCELLATION_REASON
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]["reason"] is None
        assert not ui.scenario.calendar.writes
        app.single.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_reason_accepts_exactly_five_hundred_characters(reason_ui):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        await preview(app, reasons=True)
        await app.send(data=app.button("cancel_reason:custom:"))
        await app.send("я" * 500)
        assert app.state() is State.CONFIRMING_CANCELLATION
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]["reason"] == "я" * 500
        assert not ui.scenario.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("menu", ["/start", texts.VIEW_SESSIONS_TEXT])
async def test_menu_button_in_custom_input_is_navigation_not_a_cancellation_reason(reason_ui, menu):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        old_confirm = await preview(app, reasons=True)
        await app.send(data=app.button("cancel_reason:custom:"))
        old_skip = app.button("cancel_reason:skip:")
        app.request.calls.clear()
        await app.send(menu)
        assert app.state() is not State.CANCELLATION_REASON
        assert_draft_cleared(app)
        await app.send(data=old_confirm)
        await app.send(data=old_skip)
        app.single.assert_not_awaited()
        app.bulk.assert_not_awaited()
        assert not ui.scenario.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
async def test_legacy_keep_from_custom_input_preserves_all_appointments_and_the_regular_rule(reason_ui, scope):
    ui = reason_ui
    rule_id, _ = await seed(ui)
    before = deepcopy(ui.scenario.calendar.events)
    async with ui.application() as app:
        old_confirm = await preview(app, scope, reasons=True)
        await app.send(data=app.button("cancel_reason:custom:"))
        assert not any(":keep:" in button["callback_data"] for button in current_buttons(app))
        token = app.app.user_data[101][c.UD_CANCEL_REASON_TOKEN]
        await app.send(data=f"cancel_reason:keep:{token}")
        assert app.state() is State.CHOOSING
        assert_draft_cleared(app)
        await app.send(data=old_confirm)
        assert ui.scenario.calendar.events == before
        assert not ui.scenario.calendar.writes
        app.single.assert_not_awaited()
        app.bulk.assert_not_awaited()
        with ui.scenario.db.get_session() as session:
            assert RecurringBookingRepository(session).get_by_chat_id(101).id == rule_id


@pytest.mark.asyncio
async def test_another_client_cannot_choose_a_reason_or_confirm_someone_elses_cancellation(reason_ui):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        previous_confirm = await preview(app, reasons=True)
        reason_callback = app.button("cancel_reason:sick:")
        await app.send(data=reason_callback, user_id=202)
        await app.send(data=previous_confirm, user_id=202)
        assert not ui.scenario.calendar.writes
        app.single.assert_not_awaited()
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]["reason"] is None
        await app.send(data=app.button("cancel_reason:review:"))
        await app.send(data=confirmation(app, "single"))
        assert len(ui.scenario.calendar.writes) == 1
        assert "cancellation_reason" not in app.single.await_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single", "all"])
@pytest.mark.parametrize("stage", ["options", "custom"])
async def test_old_confirmation_cannot_cancel_while_a_reason_is_being_chosen(reason_ui, scope, stage):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        old_confirm = await preview(app, scope, reasons=True)
        if stage == "custom":
            await app.send(data=app.button("cancel_reason:custom:"))
        assert c.UD_CANCEL_CONFIRM_TOKEN not in app.app.user_data[101]
        assert c.UD_CANCEL_ALL_TOKEN not in app.app.user_data[101]
        await app.send(data=old_confirm)
        app.single.assert_not_awaited()
        app.bulk.assert_not_awaited()
        assert not ui.scenario.calendar.writes


@pytest.mark.asyncio
async def test_photo_instead_of_custom_text_keeps_input_open_without_calendar_changes(reason_ui):
    ui = reason_ui
    await seed(ui)
    async with ui.application() as app:
        await preview(app, reasons=True)
        await app.send(data=app.button("cancel_reason:custom:"))
        photo = Update.de_json({
            "update_id": 9000,
            "message": {"message_id": 9000, "date": 1,
                        "from": {"id": 101, "is_bot": False, "first_name": "Synthetic client"},
                        "chat": {"id": 101, "type": "private"},
                        "photo": [{"file_id": "synthetic", "file_unique_id": "synthetic", "width": 1, "height": 1}]},
        }, app.app.bot)
        await app.app.process_update(photo)
        assert app.state() is State.CANCELLATION_REASON
        assert app.app.user_data[101][c.UD_CANCEL_REASON_DRAFT]["reason"] is None
        await app.send(data=app.button("cancel_reason:skip:"))
        assert app.state() is State.CONFIRMING_CANCELLATION
        app.single.assert_not_awaited()
        assert not ui.scenario.calendar.writes
