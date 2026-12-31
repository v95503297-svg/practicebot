"""Offline PTB routing + real SQLite/services; no live Telegram or Calendar."""

from contextlib import asynccontextmanager
from copy import deepcopy
import datetime as dt
import inspect
import json
from types import SimpleNamespace

import pytest
from scenario_support import seed_completed_meeting
from telegram import CallbackQuery, InaccessibleMessage, Update
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

from appointment_bot import bot_keyboards, google_calendar_services as calendar, texts
from appointment_bot.access_control import UserAccessRepository, build_access_handler
from appointment_bot.appointment_cards import appointment_ics, appointment_reference
from appointment_bot.containers import Container
from appointment_bot.database_models import Client, PendingReschedule, RecurringBooking, RecurringBookingSkip
from appointment_bot.handlers import cancellation_handlers, constants as c, reschedule_handlers, start_handlers
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler
from appointment_bot.scheduler import SchedulerService
from appointment_bot.scheduler_reminders import ReminderScheduler
from test_menu_scenarios import BOT_USER, OfflineTelegramRequest


class CardRequest(OfflineTelegramRequest):
    async def do_request(self, url, method, request_data=None, **kwargs):
        if url.rsplit("/", 1)[-1] != "sendDocument":
            return await super().do_request(url, method, request_data=request_data, **kwargs)
        parameters = request_data.parameters
        result = {"message_id": 500, "date": 1, "from": BOT_USER,
                  "chat": {"id": int(parameters["chat_id"]), "type": "private"}}
        self.calls.append({"method": "sendDocument", "parameters": parameters, "result": result})
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.fixture
def cards(booking_scenario):
    scenario = booking_scenario
    container = Container()
    container.db.override(scenario.db)
    container.booking_service.override(scenario.booking)
    original_functions = {name: value for name, value in vars(cancellation_handlers).items()
                          if inspect.isfunction(value)}
    container.wire(modules=[cancellation_handlers])

    @asynccontextmanager
    async def application():
        request, errors = CardRequest(), []
        app = (Application.builder().token("123:offline-test-token").request(request)
               .get_updates_request(CardRequest()).updater(None).job_queue(None)
               .concurrent_updates(False).build())
        app.bot_data.update(db=scenario.db, di_container=container,
                            scheduler_service=SchedulerService(scenario.db, scenario.booking))
        conversation = build_conversation_handler()
        app.add_handler(build_access_handler(scenario.db), group=-100)
        app.add_handler(reschedule_handlers.build_pending_reschedule_guard(scenario.db), group=-90)
        app.add_handler(conversation)
        app.add_handler(CallbackQueryHandler(start_handlers.recover_stale_callback_after_restart))
        app.add_handler(MessageHandler(
            filters.TEXT & ~filters.COMMAND, start_handlers.recover_conversation_after_restart,
        ))

        async def error_handler(_update, context):
            errors.append(type(context.error).__name__)

        app.add_error_handler(error_handler)
        sequence = 0

        async def send(data=None, *, text=None, user_id=101, chat_id=None, chat_type="private", accessible=True):
            nonlocal sequence
            sequence += 1
            payload = {"update_id": sequence, "callback_query": {
                "id": f"card-{sequence}", "chat_instance": "offline", "data": data,
                "from": {"id": user_id, "is_bot": False, "first_name": "Synthetic client"},
                "message": {"message_id": 1000, "date": 1 if accessible else 0, "from": BOT_USER,
                            "chat": {"id": user_id if chat_id is None else chat_id, "type": chat_type}},
            }}
            if data is None:
                query = payload.pop("callback_query")
                message = query["message"]
                message.update(text=text, **{"from": query["from"]})
                if text.startswith("/"):
                    message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text)}]
                payload["message"] = message
            update = Update.de_json(payload, app.bot)
            if data is not None:
                assert update.callback_query.message.is_accessible is accessible
                if not accessible:
                    query = update.callback_query
                    message = InaccessibleMessage(query.message.chat, query.message.message_id)
                    message.set_bot(app.bot)
                    query = CallbackQuery(query.id, query.from_user, query.chat_instance,
                                          message=message, data=query.data)
                    query.set_bot(app.bot)
                    update = Update(update.update_id, callback_query=query)
            await app.process_update(update)
            assert errors == []
            assert request.unexpected == []

        def button(prefix):
            for call in reversed(request.calls):
                for row in call["parameters"].get("reply_markup", {}).get("inline_keyboard", []):
                    for item in row:
                        if item.get("callback_data", "").startswith(prefix):
                            return item["callback_data"]
            raise AssertionError(f"Missing rendered callback: {prefix}")

        def reply_keyboard():
            for call in reversed(request.calls):
                if call["method"] != "sendMessage":
                    continue
                markup = call["parameters"].get("reply_markup", {})
                if "keyboard" in markup:
                    return markup
                if markup.get("remove_keyboard"):
                    return None
            return None

        async with app:
            yield SimpleNamespace(app=app, send=send, button=button, request=request,
                                  reply_keyboard=reply_keyboard,
                                  state=lambda: conversation._conversations.get((101, 101)))
        assert errors == []

    try:
        yield SimpleNamespace(scenario=scenario, application=application)
    finally:
        container.unwire()
        # DI can replace module functions when wiring. Other modules retain
        # imported facade aliases, so restore their original identities too.
        for name, function in original_functions.items():
            setattr(cancellation_handlers, name, function)


async def booked(cards):
    scenario = cards.scenario
    slot = scenario.calendar.add_slot("event-" + "x" * 180, days=2)
    await scenario.booking.book_appointment(101, "Scenario Client One", None, scenario.calendar.slot(slot))
    event = await calendar.get_event(slot["id"])
    reference = appointment_reference(event, 101)
    return event, reference


@pytest.mark.asyncio
async def test_card_from_reminder_survives_restart_reloads_profile_and_exports(cards):
    event, reference = await booked(cards)
    keyboard = bot_keyboards.appointment_card_keyboard(reference, reminder=True)
    open_button = keyboard.inline_keyboard[0][0].callback_data
    assert len(open_button.encode()) <= 64
    async with cards.application() as old:
        await old.send(open_button)
        assert old.state() is State.VIEWING_APPOINTMENTS
    async with cards.application() as new:
        assert dict(new.app.user_data) == {}
        await new.send(open_button)
        assert new.app.user_data[101][c.UD_NAME] == "Scenario Client One"
        await new.send(new.button("appointment:calendar:"))
        documents = [call for call in new.request.calls if call["method"] == "sendDocument"]
        assert len(documents) == 1
        assert documents[0]["parameters"]["chat_id"] == 101
        assert "вручную" in documents[0]["parameters"]["caption"]
        await new.send(new.button("appointment:list:"))
        assert new.button("appointment:open:") == open_button
        latest_list = next(call for call in reversed(new.request.calls)
                           if "inline_keyboard" in call["parameters"].get("reply_markup", {}))
        list_callbacks = [button["callback_data"]
                          for row in latest_list["parameters"]["reply_markup"]["inline_keyboard"]
                          for button in row]
        assert not any(value.startswith(("my_appointments:cancel:", "my_appointments:reschedule:",
                                         "my_appointments:refresh:", "my_appointments:cancel_all:"))
                       for value in list_callbacks)
        assert [key for key, _ in cards.scenario.calendar.writes] == [event["id"]]


@pytest.mark.asyncio
async def test_upcoming_card_shows_transfer_chain_without_calendar_mutations(cards):
    event, _ = await booked(cards)
    scenario = cards.scenario
    for name, days in (("moved-once", 3), ("moved-twice", 4)):
        destination = scenario.calendar.add_slot(name, days=days)
        result = await scenario.reschedule.start(101, deepcopy(event), scenario.calendar.slot(destination))
        assert result.status == "success"
        event = deepcopy(scenario.calendar.events[name])
    writes = deepcopy(scenario.calendar.writes)
    async with cards.application() as app:
        await app.send(f"appointment:open:{appointment_reference(event, 101)}")
        message = next(call["parameters"]["text"] for call in reversed(app.request.calls)
                       if call["method"] == "editMessageText")
        assert "Изменения времени встречи:" in message
        assert message.count(" → ") == 2
        assert "История изменений временно недоступна" not in message
        assert app.state() is State.VIEWING_APPOINTMENTS
    assert scenario.calendar.writes == writes


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:.*update.callback_query.*InaccessibleMessage.*:telegram.warnings.PTBUserWarning")
async def test_inaccessible_saved_card_recovers_menu_without_loading_calendar(cards, monkeypatch):
    async def unexpected_calendar_read(*args, **kwargs):
        pytest.fail("An inaccessible card must recover before reading Calendar")

    monkeypatch.setattr(calendar, "get_raw_user_appointments", unexpected_calendar_read)
    async with cards.application() as app:
        await app.send(text=texts.PROFILE_MENU_TEXT)
        assert app.state() is State.PROFILE_MENU
        user_data = app.app.user_data[101]
        user_data[c.UD_CANCEL_REASON_DRAFT] = "Synthetic reason"
        user_data[c.UD_RESCHEDULE] = {"synthetic": True}
        profile_name = "Scenario Client One"
        user_data[c.UD_NAME] = profile_name
        before = len(app.request.calls)

        # The inaccessible-message guard runs before any action dispatch.
        await app.send("appointment:cancel:" + "a" * 24, accessible=False)

        assert app.state() is State.CHOOSING
        assert app.reply_keyboard() == bot_keyboards.main_menu_keyboard(101).to_dict()
        assert user_data[c.UD_NAME] == profile_name
        assert c.UD_CANCEL_REASON_DRAFT not in user_data
        assert c.UD_RESCHEDULE not in user_data
        calls = app.request.calls[before:]
        assert any(call["method"] == "answerCallbackQuery" for call in calls)
        assert not any(call["method"] in {"editMessageText", "sendDocument"} for call in calls)
        assert any("недоступна" in call["parameters"].get("text", "") for call in calls)
    assert cards.scenario.calendar.writes == []


def test_upcoming_card_history_failure_is_explicit_and_hides_private_error(monkeypatch):
    from appointment_bot import meeting_history
    from appointment_bot.handlers.appointment_card_handlers import _history_suffix

    def unavailable(*args, **kwargs):
        raise meeting_history.HistoryUnavailable("synthetic-private-error")

    monkeypatch.setattr(meeting_history, "detail_for_event", unavailable)
    result = _history_suffix(object(), 101, {})
    assert "История изменений временно недоступна" in result
    assert "synthetic-private-error" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("previous,action", [
    # Restore each prior menu, then cover every action from the draft-bearing
    # feedback state. Menu cleanup happens before the common action dispatch.
    pytest.param(texts.THERAPIST_ABOUT_TEXT, "open", id="about-open"),
    pytest.param(texts.PROFILE_MENU_TEXT, "open", id="profile-open"),
    pytest.param("/feedback", "open", id="feedback-open"),
    pytest.param("/feedback", "calendar", id="feedback-calendar"),
    pytest.param("/feedback", "cancel", id="feedback-cancel"),
    pytest.param("/feedback", "move", id="feedback-move"),
    pytest.param("/feedback", "list", id="feedback-list"),
])
async def test_saved_card_replaces_unrelated_reply_keyboard_and_keeps_navigation(cards, previous, action):
    event, reference = await booked(cards)
    cards.scenario.calendar.add_slot("destination", days=3)
    async with cards.application() as app:
        await app.send(f"appointment:open:{reference}")
        old_action = f"appointment:open:{reference}" if action == "open" else app.button(f"appointment:{action}:")
        await app.send(text=previous)
        assert app.state() is {
            texts.THERAPIST_ABOUT_TEXT: State.THERAPIST_PAGE,
            texts.PROFILE_MENU_TEXT: State.PROFILE_MENU,
            "/feedback": State.FEEDBACK_INPUT,
        }[previous]
        assert texts.BACK_BUTTON_TEXT in repr(app.reply_keyboard())
        before = len(app.request.calls)
        await app.send(old_action)
        assert app.reply_keyboard() == bot_keyboards.main_menu_keyboard(101).to_dict()
        assert c.UD_FEEDBACK not in app.app.user_data[101]
        assert app.state() is {
            "open": State.VIEWING_APPOINTMENTS, "calendar": State.VIEWING_APPOINTMENTS,
            "list": State.VIEWING_APPOINTMENTS, "cancel": State.CONFIRMING_CANCELLATION,
            "move": State.RESCHEDULING,
        }[action]
        if action == "cancel":
            await app.send(app.button("cancel_one:back:"))
            assert app.state() is State.VIEWING_APPOINTMENTS
            await app.send(app.button("my_appointments:menu:"))
        elif action == "move":
            await app.send(app.button("move:cancel:"))
        else:
            if action != "list":
                await app.send(f"appointment:list:{reference}")
            await app.send(app.button("my_appointments:menu:"))
        assert app.state() is State.CHOOSING
        assert app.reply_keyboard() == bot_keyboards.main_menu_keyboard(101).to_dict()
        # Every visible lower action belongs to the current global menu. Its
        # profile entry and real Back route must work without restart recovery.
        await app.send(text=texts.PROFILE_MENU_TEXT)
        await app.send(text=texts.BACK_BUTTON_TEXT)
        assert app.state() is State.CHOOSING
        assert not any(call["parameters"].get("text") == texts.MSG_MENU_RESTORED_AFTER_RESTART
                       for call in app.request.calls[before:])
        assert [key for key, _ in cards.scenario.calendar.writes] == [event["id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "move"])
async def test_list_card_action_does_not_ask_to_select_the_same_meeting_again(cards, action):
    event, reference = await booked(cards)
    cards.scenario.calendar.add_slot("destination", days=3)
    async with cards.application() as app:
        await app.send(f"appointment:list:{reference}")
        await app.send(app.button("appointment:open:"))
        await app.send(app.button(f"appointment:{action}:"))
        if action == "cancel":
            assert app.state() is State.CONFIRMING_CANCELLATION
            assert app.button("cancel_one:confirm:")
        else:
            assert app.state() is State.RESCHEDULING
            assert app.app.user_data[101][c.UD_RESCHEDULE]["stage"] == "date"
        assert [key for key, _ in cards.scenario.calendar.writes] == [event["id"]]


@pytest.mark.asyncio
async def test_returning_to_list_after_cancellation_reads_actual_appointments(cards):
    _, reference = await booked(cards)
    async with cards.application() as app:
        await app.send(f"appointment:cancel:{reference}")
        await app.send(app.button("cancel_one:confirm:"))
        await app.send(f"appointment:list:{reference}")
        last_screen = next(call for call in reversed(app.request.calls)
                           if "inline_keyboard" in call["parameters"].get("reply_markup", {}))
        assert "записей пока нет" in last_screen["parameters"]["text"]
        actions = [button["callback_data"] for row in last_screen["parameters"]["reply_markup"]["inline_keyboard"]
                   for button in row]
        assert not any(value.startswith("appointment:open:") or "cancel" in value for value in actions)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["foreign", "forged", "group", "blocked", "pending", "deleted", "changed", "cancelled"])
async def test_unsafe_or_stale_card_cannot_show_details_or_prepare_mutation(cards, reason):
    event, reference = await booked(cards)
    db = cards.scenario.db
    options = {}
    if reason == "foreign":
        options["user_id"] = 202
    elif reason == "forged":
        reference = "0" * 24
    elif reason == "group":
        options.update(chat_id=-100123, chat_type="group")
    elif reason == "blocked":
        with db.get_session() as session:
            UserAccessRepository(session).set_blocked(101, True, expected=False, actor=1001)
    elif reason == "pending":
        with db.get_session() as session:
            session.add(PendingReschedule(chat_id=101, payload="{}"))
            session.commit()
    elif reason == "deleted":
        with db.get_session() as session:
            session.delete(session.get(Client, 101))
            session.commit()
    elif reason == "changed":
        cards.scenario.calendar.events[event["id"]]["end"]["dateTime"] = (
            dt.datetime.fromisoformat(event["end"]["dateTime"]) + dt.timedelta(minutes=15)
        ).isoformat()
    elif reason == "cancelled":
        cards.scenario.calendar.events[event["id"]]["status"] = "cancelled"
    before = deepcopy(cards.scenario.calendar.writes)
    async with cards.application() as app:
        await app.send(f"appointment:cancel:{reference}", **options)
        assert all(c.UD_CANCEL_PREVIEW not in data and c.UD_RESCHEDULE not in data
                   for data in app.app.user_data.values())
        assert not any("reply_markup" in call["parameters"] and "inline_keyboard" in call["parameters"]["reply_markup"]
                       for call in app.request.calls)
    assert cards.scenario.calendar.writes == before


@pytest.mark.asyncio
async def test_card_cancel_uses_one_confirmation_and_rejects_changed_etag(cards):
    event, reference = await booked(cards)
    async with cards.application() as app:
        await app.send(f"appointment:cancel:{reference}")
        assert app.state() is State.CONFIRMING_CANCELLATION
        confirm = app.button("cancel_one:confirm:")
        assert len(cards.scenario.calendar.writes) == 1
        cards.scenario.calendar.events[event["id"]]["etag"] = '"externally-changed"'
        await app.send(confirm)
        await app.send(confirm)
        assert len(cards.scenario.calendar.writes) == 1
        await app.send(f"appointment:cancel:{reference}")
        confirm = app.button("cancel_one:confirm:")
        await app.send(confirm)
        await app.send(confirm)
        assert len(cards.scenario.calendar.writes) == 2
        assert await calendar.get_raw_user_appointments(101) == []


@pytest.mark.asyncio
async def test_card_move_starts_at_dates_and_keeps_original_until_confirmation(cards):
    event, reference = await booked(cards)
    target = cards.scenario.calendar.add_slot("destination", days=3)
    async with cards.application() as app:
        await app.send(f"appointment:move:{reference}")
        assert app.state() is State.RESCHEDULING
        assert app.app.user_data[101][c.UD_RESCHEDULE]["stage"] == "date"
        await app.send(app.button("move:pick_"))
        await app.send(app.button("move:pick_"))
        assert app.app.user_data[101][c.UD_RESCHEDULE]["stage"] == "confirm"
        assert {item["id"] for item in await calendar.get_raw_user_appointments(101)} == {event["id"]}
        confirm = app.button("move:confirm:")
        await app.send(confirm)
        await app.send(confirm)
        assert {item["id"] for item in await calendar.get_raw_user_appointments(101)} == {target["id"]}
        assert [key for key, _ in cards.scenario.calendar.writes] == [event["id"], target["id"], event["id"]]


@pytest.mark.asyncio
async def test_reminder_sends_read_only_shortcuts_for_the_actual_event(cards):
    event, reference = await booked(cards)
    with cards.scenario.db.get_session() as session:
        session.get(Client, 101).reminder_hours = 72
        session.commit()
    await ReminderScheduler(cards.scenario.db).check_and_send_reminders(cards.scenario.context)
    call = cards.scenario.bot.send_message.await_args
    assert call.kwargs["chat_id"] == 101
    actions = [button.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for button in row]
    assert actions == [f"appointment:open:{reference}", "session_link:open",
                       f"appointment:move:{reference}", f"appointment:cancel:{reference}"]
    assert len(cards.scenario.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "move"])
async def test_card_confirmation_preserves_rule_and_records_original_recurring_skip(cards, action):
    seed_completed_meeting(cards.scenario)
    scenario = cards.scenario
    first = scenario.calendar.add_slot("first-regular", days=2)
    scenario.calendar.add_slot("moved", days=3)
    start = dt.datetime.fromisoformat(first["start"]["dateTime"])
    created = await scenario.recurring.replace_subscription_and_book(
        chat_id=101, day_of_week=start.weekday(), time=start.strftime("%H:%M"),
        user_name="Scenario Client One", telegram_contact=None,
        slot_info=scenario.calendar.slot(first), expected_rule=(),
    )
    event = await calendar.get_event(first["id"])
    async with cards.application() as app:
        await app.send(f"appointment:{action}:{appointment_reference(event, 101)}")
        if action == "move":
            await app.send(app.button("move:pick_"))
            await app.send(app.button("move:pick_"))
        assert len(scenario.calendar.writes) == 1
        await app.send(app.button("move:confirm:" if action == "move" else "cancel_one:confirm:"))
        with scenario.db.get_session() as session:
            rule = session.get(RecurringBooking, created.subscription_id)
            assert (rule.day_of_week, rule.time) == (start.weekday(), start.strftime("%H:%M"))
            assert [(row.subscription_id, row.target_date) for row in session.query(RecurringBookingSkip)] == [
                (rule.id, start.date().isoformat()),
            ]
        expected = {"moved"} if action == "move" else set()
        assert {item["id"] for item in await calendar.get_raw_user_appointments(101)} == expected


def test_ics_has_utc_times_and_neutral_metadata_without_private_fields():
    event = {"id": "private-google-event", "summary": "PRIVATE NAME\r\nATTENDEE:private@example.invalid",
             "description": "https://private.invalid/secret", "location": "PRIVATE ADDRESS",
             "start": {"dateTime": "2030-01-02T10:00:00+03:00"},
             "end": {"dateTime": "2030-01-02T11:00:00+03:00"},
             "extendedProperties": {"private": {"telegram_chat_id": "101", "secret": "private-token"}}}
    raw = appointment_ics(event, 101)
    assert b"DTSTART:20300102T070000Z\r\nDTEND:20300102T080000Z" in raw
    assert "SUMMARY:Встреча\r\n".encode() in raw
    assert raw.count(b"BEGIN:VEVENT\r\n") == 1
    assert raw.endswith(b"END:VEVENT\r\nEND:VCALENDAR\r\n")
    assert all(len(line) <= 75 for line in raw.split(b"\r\n"))
    assert b"\n" not in raw.replace(b"\r\n", b"")
    for private in (b"private", b"PRIVATE NAME", b"ATTENDEE:", b"URL:", b"DESCRIPTION:", b"LOCATION:", b"telegram"):
        assert private not in raw
    same = deepcopy(event)
    for part in ("start", "end"):
        same[part]["dateTime"] = dt.datetime.fromisoformat(event[part]["dateTime"]).astimezone(dt.timezone.utc).isoformat()
    assert appointment_reference(same, 101) == appointment_reference(event, 101)
    assert appointment_reference(event, 202) != appointment_reference(event, 101)
