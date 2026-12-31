"""Transport errors cannot consume an authorized operation without performing it.

These are handler-boundary checks: database/calendar services and rendering are
mocked. Existing dialog scenarios cover navigation, snapshots and authorization.
"""

import asyncio
import inspect
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import BadRequest, TimedOut
from telegram.ext import ApplicationHandlerStop

from appointment_bot.handlers import (
    admin_absence_handlers as absence,
    admin_archive_handlers as archive,
    admin_attendance_handlers as attendance,
    admin_client_card_handlers as card,
    admin_digest_handlers as digest,
    admin_panel_handlers as panel,
    admin_session_link_handlers as link,
    constants as c,
    profile_deletion_handlers as profile,
    reschedule_handlers as reschedule,
    subscription_pause_handlers as pause,
    waitlist_handlers as waitlist,
)


CASES = (
    "archive", "link_save", "link_remove", "card_cancel", "card_move",
    "attendance_mark", "attendance_undo", "absence_save", "absence_remove",
    "digest", "waitlist", "pause", "profile_db", "profile_all", "broadcast_cancel",
)


@pytest.fixture
def action_case(request, mocker):
    """Prepare a real valid handler confirmation with an observable write boundary."""
    name = request.param
    token = "a" * 16
    data = {"token": token, "expires": time.monotonic() + 60,
            "admin_id": 1001, "owner": 1001}
    message = NS(message_id=11, reply_text=AsyncMock())
    query = NS(message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
    update = NS(callback_query=query, effective_user=NS(id=1001),
                effective_chat=NS(id=1001, type="private"),
                effective_message=message, message=None)
    context = NS(user_data={}, bot_data={}, bot=NS(send_message=AsyncMock()))
    mocker.patch.object(panel, "authorize", AsyncMock(return_value=True))
    write = AsyncMock()

    if name == "archive":
        key, prefix, action, handler = c.UD_ADMIN_CLIENT_ARCHIVE, "admin_archive", "confirm", archive.callback
        preview = NS(snapshot=object())
        data.update(client_id=2002, stage="confirm", preview=preview)
        write = Mock()
        mocker.patch.object(archive, "_service", return_value=NS(
            preview=AsyncMock(return_value=preview), set_archived=write))
        mocker.patch.object(archive, "_render", AsyncMock())
    elif name.startswith("link_"):
        key, prefix, handler = c.UD_ADMIN_SESSION_LINK, "admin_link", link.handle_link
        action = "confirm_save" if name == "link_save" else "confirm_remove"
        data.update(client_id=2002, stage="save_confirm" if name == "link_save" else "remove_confirm",
                    preview=object())
        context.bot_data["session_link_service"] = NS(save=write, remove=write)
        mocker.patch.object(link, "_show", AsyncMock())
    elif name.startswith("card_"):
        key, prefix, handler = c.UD_ADMIN_CLIENT_CARD, "admin_card", card.handle_card
        action = "confirm_cancel" if name == "card_cancel" else "confirm_move"
        data.update(client={"chat_id": 2002}, source={}, slot={},
                    phase="cancel_confirm" if name == "card_cancel" else "move_confirm")
        context.bot_data.update(db=Mock(), scheduler_service=NS(
            admin_cancel_appointment=write, admin_reschedule_appointment=write))
        write.return_value = {"cancelled": True, "status": "success", "message": "done"}
        mocker.patch.object(card.client_card, "check_access", return_value={"blocked": False})
        mocker.patch.object(card, "_render", AsyncMock())
    elif name.startswith("attendance_"):
        key, prefix, handler = c.UD_ADMIN_ATTENDANCE, "admin_attendance", attendance.attendance_callback
        action = "mark" if name == "attendance_mark" else "undo"
        data.update(message_id=11, event_id="synthetic-event", snapshot=NS(
            version=1, calendar_key="calendar", start="start", end="end", identity="identity"))
        context.bot_data["attendance_service"] = NS(set_no_show=write)
        mocker.patch.object(attendance, "_show", AsyncMock())
    elif name.startswith("absence_"):
        key, prefix, handler = c.UD_ADMIN_ABSENCE, "admin_absence", absence.handle_absence
        action = "save" if name == "absence_save" else "confirm_remove"
        context.bot_data["absence_service"] = NS(save=write, remove=write)
        mocker.patch.object(absence, "show_absences", AsyncMock())
    elif name == "digest":
        key, prefix, action, handler = c.UD_ADMIN_DIGEST, "admin_digest", "toggle", digest.handle_digest
        data["preference"] = object()
        mocker.patch.object(digest, "_save", write)
    elif name == "waitlist":
        key, prefix, action, handler = c.UD_WAITLIST_DRAFT, "waitlist", "confirm", waitlist.handle_callback
        data.update(phase="confirm", weekdays=[1], start=540, end=1080)
        write = Mock()
        context.bot_data["waitlist"] = NS(subscribe=write)
        mocker.patch.object(waitlist, "_ready", AsyncMock(return_value=True))
        mocker.patch.object(waitlist, "_status", AsyncMock())
    elif name == "pause":
        key, prefix, action, handler = c.UD_PAUSE_DRAFT, "recurring_pause", "confirm", pause.handle_callback
        data.update(phase="confirm", preview=object())
        context.bot_data["scheduler_service"] = NS(
            apply_recurring_pause=write, pauses=NS(status=Mock(return_value={})))
        mocker.patch.object(pause, "_ready", AsyncMock(return_value=True))
        mocker.patch.object(pause, "_show_status", AsyncMock())
    elif name.startswith("profile_"):
        key, prefix = c.UD_PROFILE_DELETE_TOKEN, "delete_confirm"
        action = "db_only" if name == "profile_db" else "all"
        token = "a" * 8
        context.user_data.update({c.UD_NAME: "Synthetic Client", c.UD_TELEGRAM_CONTACT: "@synthetic"})
        session = Mock()
        db = NS(get_session=Mock(return_value=session))
        write = AsyncMock(return_value=(True, 2 if action == "all" else 0))
        context.bot_data["scheduler_service"] = NS(delete_user_profile=write)
        booking = NS(cancel_all_user_appointments=AsyncMock(return_value=2))

        async def handler(update, context):
            return await inspect.unwrap(profile.handle_delete_confirmation)(
                update, context, db=db, booking_service=booking)

    elif name == "broadcast_cancel":
        key, prefix, action, handler = c.UD_ADMIN_ACTION, "admin_action", "confirm", panel.confirm_action
        data.update(action="cancel_broadcast", target=7)
        write = Mock(return_value=None)
        context.bot_data["broadcast_service"] = NS(cancel=write)
        mocker.patch.object(panel, "open_menu", AsyncMock())
    else:
        raise AssertionError(name)

    data["actions"] = {action: True}
    context.user_data[key] = token if name.startswith("profile_") else data
    query.data = f"{prefix}:{action}:{token}"

    def consumed():
        value = context.user_data.get(key)
        return value != token if name.startswith("profile_") else not isinstance(value, dict) or "token" not in value

    return NS(name=name, handler=handler, update=update, context=context, query=query, write=write,
              consumed=consumed, key=key)


@pytest.mark.asyncio
@pytest.mark.parametrize("action_case", CASES, indirect=True)
@pytest.mark.parametrize("error", [BadRequest("Query is too old"), TimedOut()], ids=["expired_ack", "timeout_ack"])
async def test_confirmation_survives_ack_error_and_cannot_be_replayed(action_case, error):
    case = action_case

    async def unavailable_ack(*args, **kwargs):
        assert case.consumed(), "Consume before the first asynchronous operation"
        raise error

    case.query.answer.side_effect = unavailable_ack
    await case.handler(case.update, case.context)
    case.write.assert_called_once()
    if isinstance(case.write, AsyncMock):
        case.write.assert_awaited_once()
    assert case.consumed()
    case.query.answer.side_effect = None
    await case.handler(case.update, case.context)
    case.write.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("action_case", CASES, indirect=True)
async def test_confirmation_does_not_swallow_task_cancellation(action_case):
    case = action_case
    case.query.answer.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await case.handler(case.update, case.context)
    assert case.consumed()
    case.write.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("action_case", CASES, indirect=True)
async def test_invalid_confirmation_cannot_reach_mutation(action_case):
    case = action_case
    case.query.data = case.query.data.rsplit(":", 1)[0] + ":" + "b" * (8 if case.name.startswith("profile_") else 16)
    await case.handler(case.update, case.context)
    case.write.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("action_case", ["profile_db", "profile_all"], indirect=True)
@pytest.mark.parametrize("error", [BadRequest("Message unavailable"), TimedOut()])
async def test_successful_profile_deletion_clears_identity_even_if_telegram_fails(action_case, error):
    case = action_case
    case.query.edit_message_text.side_effect = error
    case.context.bot.send_message.side_effect = error
    with pytest.raises(type(error)):
        await case.handler(case.update, case.context)
    case.write.assert_awaited_once_with(
        1001, delete_calendar_appointments=case.name == "profile_all", broadcast_service=None)
    assert c.UD_NAME not in case.context.user_data
    assert c.UD_TELEGRAM_CONTACT not in case.context.user_data
    assert case.consumed()


@pytest.mark.asyncio
@pytest.mark.parametrize("action_case", ["profile_db"], indirect=True)
async def test_failed_profile_deletion_preserves_profile_cache(action_case):
    case = action_case
    case.write.return_value = (False, 0)
    await case.handler(case.update, case.context)
    assert case.context.user_data[c.UD_NAME] == "Synthetic Client"
    assert case.context.user_data[c.UD_TELEGRAM_CONTACT] == "@synthetic"


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True], ids=["message", "callback"])
@pytest.mark.parametrize("error", [BadRequest("unavailable"), TimedOut(), RuntimeError("delivery failure"), asyncio.CancelledError()],
                         ids=["bad_request", "timeout", "unexpected", "cancelled"])
async def test_pending_move_guard_rejects_actions_but_preserves_task_cancellation(callback, error):
    session = Mock()
    session.query.return_value.filter_by.return_value.first.return_value = object()
    manager = Mock(__enter__=Mock(return_value=session), __exit__=Mock(return_value=False))
    db = NS(get_session=Mock(return_value=manager))
    message = NS(text="not a readonly shortcut", reply_text=AsyncMock(side_effect=error))
    query = NS(data="booking_confirm:aaaaaaaa", answer=AsyncMock(side_effect=error)) if callback else None
    update = NS(effective_user=NS(id=2002), callback_query=query, effective_message=message)
    expected = asyncio.CancelledError if isinstance(error, asyncio.CancelledError) else ApplicationHandlerStop
    with pytest.raises(expected):
        await reschedule.build_pending_reschedule_guard(db).callback(update, NS())


@pytest.mark.asyncio
@pytest.mark.parametrize("action_case", ["profile_db"], indirect=True)
async def test_profile_deletion_clears_cache_before_cancellation_of_final_delivery(action_case):
    case = action_case
    case.query.edit_message_text.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await case.handler(case.update, case.context)
    case.write.assert_called_once()
    assert not set(c.PROFILE_KEYS).intersection(case.context.user_data)
