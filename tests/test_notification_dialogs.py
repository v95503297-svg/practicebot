"""Successful dialogs acknowledge durable client notices instead of resending."""

import pytest

from appointment_bot.handlers import booking_handlers
from appointment_bot.notifications import NotificationService
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService
from appointment_bot.therapist_profile import FIRST_SESSION_PREPARATION_TEXT
from test_booking_scenarios import booking_preview, cancel_through_dialog, dialog, appointment_ids


@pytest.mark.asyncio
async def test_production_wired_booking_and_cancel_acknowledge_client_notices(booking_scenario):
    scene = booking_scenario
    notifications = NotificationService(scene.db)
    scene.booking = BookingService(notifications)
    scheduler = SchedulerService(scene.db, scene.booking, notifications=notifications)
    context = dialog(scene, scheduler=scheduler)
    context.bot_data["notifications"] = notifications
    scene.calendar.add_slot("session")
    request = await booking_preview(scene, context, "session")

    await booking_handlers.handle_booking_confirmation(request, context, booking_service=scene.booking)
    assert await appointment_ids(101) == {"session"}
    assert notifications.summary()["sent"] == 2
    assert notifications.summary()["pending"] == 1
    # The successful booking screen acknowledges its confirmation, not the
    # separate preparation note. The next delivery pass sends only that note.
    assert (await notifications.deliver(scene.bot))["sent"] == 1
    assert scene.bot.send_message.await_args.kwargs == {
        "chat_id": 101, "text": FIRST_SESSION_PREPARATION_TEXT,
    }
    assert notifications.summary()["pending"] == 0
    await cancel_through_dialog(scene, context)
    assert await appointment_ids(101) == set()
    assert notifications.summary()["sent"] == 5
    assert notifications.summary()["pending"] == 0

    sent = scene.bot.send_message.await_count
    reopened_queue = NotificationService(scene.db)
    assert await reopened_queue.deliver(scene.bot) == dict(sent=0, retry=0, failed=0, suppressed=0)
    assert scene.bot.send_message.await_count == sent
    assert [event_id for event_id, _ in scene.calendar.writes] == ["session", "session"]
