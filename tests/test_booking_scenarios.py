"""Chained dialogs/services with real SQLite and an offline Calendar HTTP boundary.

These are not live Telegram/Google end-to-end tests. Telegram delivery is mocked;
the other scenario module exercises actual Application routing separately.
"""

import asyncio
import datetime as dt
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from scenario_support import seed_completed_meeting
from telegram.ext import ApplicationHandlerStop

from appointment_bot import booking_policy, bot_keyboards, google_calendar_services as calendar, meeting_history, texts
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import BlockedUser, MeetingHistoryChange, MeetingRecord, SessionAttendance
from appointment_bot.handlers import booking_handlers as booking_ui
from appointment_bot.handlers import cancellation_handlers as cancel_ui
from appointment_bot.handlers import reschedule_handlers as move_ui
from appointment_bot.handlers.states import State
from appointment_bot.rescheduling import owned
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingLimitReachedError, BookingService


def dialog(scenario, *, db=None, scheduler=None):
    db = db or scenario.db
    return SimpleNamespace(
        bot=scenario.bot,
        user_data={},
        bot_data={
            "di_container": SimpleNamespace(db=lambda: db),
            "scheduler_service": scheduler or SchedulerService(db, scenario.booking),
        },
    )


def update(chat_id=101, *, text=None, callback=None):
    chat = SimpleNamespace(id=chat_id, type="private")
    message = SimpleNamespace(chat=chat, text=text, reply_text=AsyncMock())
    query = None if callback is None else SimpleNamespace(
        data=callback, message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        effective_chat=chat, effective_user=SimpleNamespace(id=chat_id),
        effective_message=message, message=message if query is None else None,
        callback_query=query,
    )


def button(reply_method, prefix):
    """Use the callback actually rendered, including its generated one-use token."""
    keyboard = reply_method.await_args.kwargs["reply_markup"].inline_keyboard
    matches = [b.callback_data for row in keyboard for b in row
               if b.callback_data and b.callback_data.startswith(prefix)]
    assert len(matches) == 1, (prefix, matches)
    return matches[0]


async def booking_preview(scenario, context, event_id, chat_id=101):
    item = scenario.calendar.events[event_id]
    date = item["start"]["dateTime"].split("T")[0]
    time = item["start"]["dateTime"].split("T")[1][:5]
    request = update(chat_id, text=texts.BOOK_SESSION_TEXT)
    assert await booking_ui.initiate_date_selection_for_booking(
        request, context, booking_service=scenario.booking,
    ) is State.DATE
    date_button = button(request.message.reply_text.return_value.edit_text, f"select_date:{date}")
    request = update(chat_id, callback=date_button)
    assert await booking_ui.handle_date_callback(request, context) is State.TIME
    request.callback_query.data = button(request.callback_query.edit_message_text, f"select_time:{time}")
    assert await booking_ui.handle_time_callback(request, context) is State.CONFIRMING_BOOKING
    request.callback_query.data = button(request.callback_query.edit_message_text, "booking_confirm:")
    return request


async def cancel_through_dialog(scenario, context, *, db=None):
    request = update(callback="appointments:cancel")
    assert await cancel_ui.initiate_cancel_flow(request, context) is State.CANCEL_DATE
    request.callback_query.data = button(request.callback_query.edit_message_text, "select_cancel:")
    assert await cancel_ui.handle_cancel_callback(
        request, context, booking_service=scenario.booking, db=db or scenario.db,
    ) is State.CONFIRMING_CANCELLATION
    request.callback_query.data = button(request.callback_query.edit_message_text, "cancel_one:confirm:")
    assert await cancel_ui.handle_cancel_callback(
        request, context, booking_service=scenario.booking, db=db or scenario.db,
    ) is State.CHOOSING
    return request


async def appointment_ids(chat_id):
    return {e["id"] for e in await calendar.get_raw_user_appointments(chat_id)}


@pytest.mark.asyncio
async def test_booking_move_cancel_dialogs_preserve_other_client_and_allow_rebooking(booking_scenario):
    scenario = booking_scenario
    scenario.calendar.add_slot("original", days=2)
    scenario.calendar.add_slot("destination", days=3)
    foreign = scenario.calendar.add_slot("other-client", days=4)
    await scenario.booking.book_appointment(202, "Other test client", None, scenario.calendar.slot(foreign))
    foreign_before = deepcopy(scenario.calendar.events["other-client"])
    context = dialog(scenario)

    request = await booking_preview(scenario, context, "original")
    assert await appointment_ids(101) == set()  # Preview must not book anything.
    assert await booking_ui.handle_booking_confirmation(
        request, context, booking_service=scenario.booking,
    ) is State.CHOOSING
    assert await appointment_ids(101) == {"original"}

    request = update(callback="appointments:move")
    assert await move_ui.begin_reschedule(request, context) is State.RESCHEDULING
    for _ in range(3):  # Source -> date -> time -> confirmation, all generated callbacks.
        request.callback_query.data = button(request.callback_query.edit_message_text, "move:pick_0:")
        assert await move_ui.handle_reschedule(request, context) is State.RESCHEDULING
    assert await appointment_ids(101) == {"original"}
    request.callback_query.data = button(request.callback_query.edit_message_text, "move:confirm:")
    assert await move_ui.handle_reschedule(request, context) is State.CHOOSING
    assert await appointment_ids(101) == {"destination"}
    assert scenario.reschedule.pending(101) is None

    cancel_request = await cancel_through_dialog(scenario, context)
    assert await appointment_ids(101) == set()
    writes_after_cancel = len(scenario.calendar.writes)
    assert await cancel_ui.handle_cancel_callback(
        cancel_request, context, booking_service=scenario.booking, db=scenario.db,
    ) is State.CHOOSING
    assert len(scenario.calendar.writes) == writes_after_cancel
    assert context.bot.send_message.await_args.kwargs["reply_markup"] == bot_keyboards.main_menu_keyboard(101)

    # The freed time must be selectable and bookable again, with its new ETag.
    request = await booking_preview(scenario, context, "destination")
    assert await booking_ui.handle_booking_confirmation(
        request, context, booking_service=scenario.booking,
    ) is State.CHOOSING
    assert await appointment_ids(101) == {"destination"}
    assert await appointment_ids(202) == {"other-client"}
    assert scenario.calendar.events["other-client"] == foreign_before
    assert [key for key, _ in scenario.calendar.writes] == [
        "other-client", "original", "destination", "original", "destination", "destination",
    ]


@pytest.mark.asyncio
async def test_two_confirmed_previews_race_for_one_slot_then_replay_without_second_write(booking_scenario):
    scenario = booking_scenario
    original = scenario.calendar.add_slot("shared")
    contexts = {chat_id: dialog(scenario) for chat_id in (101, 202)}
    requests = {chat_id: await booking_preview(scenario, contexts[chat_id], "shared", chat_id)
                for chat_id in contexts}
    confirmations_started = set()
    both_started = asyncio.Event()

    async def wait_for_other_confirmation(event_id, body):
        assert event_id == "shared"
        # The shared availability lock intentionally serializes Calendar PUTs.
        # Keep the first PUT in flight until the other confirmation starts,
        # rather than requiring a second PUT to enter this locked section.
        await both_started.wait()

    async def confirm(chat_id):
        confirmations_started.add(chat_id)
        if len(confirmations_started) == 2:
            both_started.set()
        return await booking_ui.handle_booking_confirmation(
            requests[chat_id], contexts[chat_id], booking_service=scenario.booking,
        )

    scenario.calendar.before_write = wait_for_other_confirmation
    results = await asyncio.wait_for(asyncio.gather(*(
        confirm(chat_id) for chat_id in contexts
    )), timeout=5)
    scenario.calendar.before_write = None
    assert confirmations_started == {101, 202}
    assert results == [State.CHOOSING, State.CHOOSING]
    assert len(scenario.calendar.writes) == 1
    # Both previews carry the original ETag. The HTTP harness accepts the first
    # conditional PUT and rejects the stale second one, even when serialized.
    assert sum(method == "PUT" and event_id == "shared"
               for method, event_id, _ in scenario.calendar.requests) == 2
    assert scenario.calendar.events["shared"]["etag"] != original["etag"]
    winner = int(scenario.calendar.events["shared"]["extendedProperties"]["private"]["telegram_chat_id"])
    loser = next(chat_id for chat_id in contexts if chat_id != winner)
    assert await appointment_ids(winner) == {"shared"}
    assert await appointment_ids(loser) == set()
    requests[loser].callback_query.edit_message_text.assert_awaited_with(texts.MSG_SLOT_NO_LONGER_AVAILABLE)

    for chat_id in contexts:
        assert await booking_ui.handle_booking_confirmation(
            requests[chat_id], contexts[chat_id], booking_service=scenario.booking,
        ) is State.CHOOSING
    assert len(scenario.calendar.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted_write", ["destination", "original"])
async def test_interrupted_move_reopens_journal_recovers_once_and_can_be_cancelled(
    booking_scenario, interrupted_write,
):
    scenario = booking_scenario
    original = scenario.calendar.add_slot("original", days=2)
    destination = scenario.calendar.add_slot("destination", days=3)
    await scenario.booking.book_appointment(101, "Test client", None, scenario.calendar.slot(original))
    scheduler = SchedulerService(scenario.db, scenario.booking)
    scenario.calendar.interrupt_after_write_id = interrupted_write
    with pytest.raises(asyncio.CancelledError):
        await scheduler.reschedule_appointment(
            101, await calendar.get_event("original"), scenario.calendar.slot(destination),
        )
    assert scheduler.rescheduling.pending(101)
    assert owned(scenario.calendar.events["original"], 101) or owned(scenario.calendar.events["destination"], 101)

    # Discard the old services/connections: recovery must use the SQLite journal,
    # not any operation state retained by the original service instance.
    url = str(scenario.db.engine.url)
    scenario.db.engine.dispose()
    reopened = Database(url)
    try:
        recovered_scheduler = SchedulerService(reopened, BookingService())
        context = dialog(scenario, db=reopened, scheduler=recovered_scheduler)
        blocked_request = update(callback="cancel_all:request")
        with pytest.raises(ApplicationHandlerStop):
            await move_ui.build_pending_reschedule_guard(reopened).callback(blocked_request, context)
        assert blocked_request.callback_query.answer.await_args.kwargs["show_alert"] is True

        notification_count = scenario.bot.send_message.await_count
        await recovered_scheduler.recover_reschedules(context)
        assert recovered_scheduler.rescheduling.pending(101) is None
        assert await appointment_ids(101) == {"destination"}
        assert [key for key, _ in scenario.calendar.writes] == ["original", "destination", "original"]
        notifications = scenario.bot.send_message.await_args_list[notification_count:]
        assert [call.args[0] for call in notifications] == [101, settings.NOTIFY_USER_ID]
        assert notifications[0].kwargs["reply_markup"] == bot_keyboards.main_menu_keyboard(101)
        notification_count = scenario.bot.send_message.await_count
        await recovered_scheduler.recover_reschedules(context)
        assert len(scenario.calendar.writes) == 3
        assert scenario.bot.send_message.await_count == notification_count

        await cancel_through_dialog(scenario, context, db=reopened)
        assert await appointment_ids(101) == set()
        assert [key for key, _ in scenario.calendar.writes] == ["original", "destination", "original", "destination"]
    finally:
        reopened.engine.dispose()

@pytest.mark.asyncio
async def test_two_different_previews_before_first_session_share_one_slot_allowance(booking_scenario):
    case = booking_scenario
    service = BookingService(db=case.db)
    slots = [case.calendar.slot(case.calendar.add_slot(f"new-{i}", days=i + 2)) for i in range(2)]
    results = await asyncio.gather(
        *(service.book_appointment(101, "Synthetic", None, slot) for slot in slots), return_exceptions=True,
    )
    assert results.count(True) == 1
    assert sum(isinstance(result, BookingLimitReachedError) for result in results) == 1
    assert len(case.calendar.writes) == 1
    assert await service.check_booking_limit(101)
    assert not await service.check_booking_limit(202)
    assert not await service.check_booking_limit(101, self_service=False)
    event_id, = await appointment_ids(101)
    assert await service.cancel_appointment(event_id, 101)
    assert not await service.check_booking_limit(101)
    assert not await meeting_history.completed_session(case.db, 101)
    assert await service.book_appointment(101, "Synthetic", None, case.calendar.slot("new-1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "foreign", "ongoing", "no-show", "cancelled", "uncertain", "pending", "deleted", "moved", "tentative",
])
async def test_unproven_session_cannot_authorize_recurring_even_via_service(booking_scenario, reason):
    case = booking_scenario
    event = seed_completed_meeting(case, 202 if reason == "foreign" else 101)
    if reason == "deleted":
        case.calendar.events.pop(event["id"])
    elif reason == "tentative":
        event["status"] = "tentative"
    elif reason == "moved":
        event["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif reason == "pending":
        meeting_history.prepare(case.db, "pending-cancel", 101, "cancelled", before=event)
    elif reason != "foreign":
        with case.db.get_session() as session:
            row = session.query(MeetingRecord).one()
            if reason == "no-show":
                session.add(SessionAttendance(
                    chat_id=101, event_id=row.event_id, calendar_key=row.calendar_key, identity=row.identity,
                    start_iso=row.start_iso, end_iso=row.end_iso, marked_by=999,
                    version="a" * 32, no_show=1, marked_at=int(time.time()),
                ))
            elif reason == "ongoing":
                end = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=15)
                row.end_iso = event["end"]["dateTime"] = end.isoformat(timespec="microseconds")
            else:
                row.state = reason
            session.commit()
    slot = case.calendar.slot(case.calendar.add_slot("new"))
    with pytest.raises(booking_policy.BookingRestricted, match="после первой встречи"):
        await case.recurring.replace_subscription_and_book(
            101, (case.calendar.today + dt.timedelta(days=2)).weekday(), "12:00", "Synthetic", None, slot,
        )
    assert not case.calendar.writes
    assert not await BookingService(db=case.db).check_booking_limit(101, [])
    assert await BookingService(db=case.db).check_booking_limit(101, [slot], verify=True)


@pytest.mark.asyncio
async def test_returning_client_keeps_four_and_rechecks_no_show_after_calendar_read(booking_scenario, monkeypatch):
    case = booking_scenario
    seed_completed_meeting(case)
    service = BookingService(db=case.db)
    for count in range(5):
        assert await service.check_booking_limit(101, [{}] * count, verify=True) == (count == 4)
    original = meeting_history.calendar.get_event

    async def mark_no_show(event_id):
        event = await original(event_id)
        with case.db.get_session() as session:
            row = session.query(MeetingRecord).filter_by(event_id=event_id).one()
            session.add(SessionAttendance(
                chat_id=101, event_id=row.event_id, calendar_key=row.calendar_key, identity=row.identity,
                start_iso=row.start_iso, end_iso=row.end_iso, marked_by=999,
                version="f" * 32, no_show=1, marked_at=int(time.time()),
            ))
            session.commit()
        return event

    monkeypatch.setattr(meeting_history.calendar, "get_event", mark_no_show)
    assert await service.check_booking_limit(101, [{}], verify=True)
    assert not case.calendar.writes


@pytest.mark.asyncio
async def test_hourly_limit_persists_across_cancellations_and_restart_and_allows_cancellation(booking_scenario):
    case = booking_scenario
    service = BookingService(db=case.db)
    case.calendar.add_slot("one")
    for _ in range(booking_policy.MAX_CHANGES_PER_HOUR):
        assert await service.book_appointment(101, "Synthetic", None, case.calendar.slot("one"))
        assert await service.cancel_appointment("one", 101)
    restarted = BookingService(db=case.db)
    with pytest.raises(booking_policy.BookingRestricted, match="За час"):
        await restarted.book_appointment(101, "Synthetic", None, case.calendar.slot("one"))
    assert len(case.calendar.writes) == 2 * booking_policy.MAX_CHANGES_PER_HOUR
    assert not await appointment_ids(101)
    with case.db.get_session() as session:
        oldest = session.query(MeetingHistoryChange).filter_by(action="booked").first()
        oldest.confirmed_at = int(time.time()) - 3601
        session.commit()
    assert await restarted.book_appointment(101, "Synthetic", None, case.calendar.slot("one"))


@pytest.mark.asyncio
async def test_block_applied_after_preview_stops_write(booking_scenario):
    case = booking_scenario
    slot = case.calendar.slot(case.calendar.add_slot("target"))
    with case.db.get_session() as session:
        session.add(BlockedUser(chat_id=101, blocked_by=999))
        session.commit()
    with pytest.raises(booking_policy.BookingRestricted):
        await BookingService(db=case.db).book_appointment(101, "Synthetic", None, slot)
    assert not case.calendar.writes

@pytest.mark.asyncio
async def test_first_session_check_can_find_an_older_meeting_when_latest_was_removed(booking_scenario):
    case = booking_scenario
    seed_completed_meeting(case, event_id="older", days=-10)
    for i in range(1, 5):
        event = seed_completed_meeting(case, event_id=f"changed-{i}", days=-i)
        case.calendar.events.pop(event["id"])
    proof = await meeting_history.completed_session(case.db, 101, verify=True)
    assert proof.event_id == "older"
    assert len(case.calendar.requests) == 2 and not case.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_only_legacy_profile_can_use_old_calendar_records_without_opening_history(booking_scenario, legacy):
    case = booking_scenario
    with case.db.get_session() as session:
        meeting_history.ensure_profile(session, 101, legacy_import_allowed=legacy)
        session.commit()
    case.calendar.add_slot("prior", days=-2)
    item = case.calendar.events["prior"]
    item["summary"] = "Клиент записан (Synthetic)"
    item["extendedProperties"]["private"]["telegram_chat_id"] = "101"
    proof = await meeting_history.completed_session(case.db, 101, verify=True)
    assert bool(proof) is legacy
    assert bool(case.calendar.requests) is legacy
    assert not case.calendar.writes


@pytest.mark.asyncio
async def test_reschedules_share_booking_quota_and_preserve_last_session_on_rejection(booking_scenario, monkeypatch):
    case = booking_scenario
    monkeypatch.setattr(booking_policy, "MAX_CHANGES_PER_HOUR", 2)
    service = BookingService(db=case.db)
    for index in range(3):
        case.calendar.add_slot(f"move-{index}", days=index + 2)
    assert await service.book_appointment(101, "Synthetic", None, case.calendar.slot("move-0"))
    moved = await case.reschedule.start(101, deepcopy(case.calendar.events["move-0"]), case.calendar.slot("move-1"))
    assert moved.status == "success"
    before = len(case.calendar.writes)
    with pytest.raises(booking_policy.BookingRestricted):
        await case.reschedule.start(101, deepcopy(case.calendar.events["move-1"]), case.calendar.slot("move-2"))
    assert await appointment_ids(101) == {"move-1"}
    assert len(case.calendar.writes) == before and not case.reschedule.pending(101)
    assert await service.cancel_appointment("move-1", 101)
