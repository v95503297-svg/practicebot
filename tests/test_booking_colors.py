"""Booking colours through real services and an offline Calendar HTTP boundary."""

import asyncio
from copy import deepcopy

import httpx
import pytest

from appointment_bot import google_calendar_client, google_calendar_services as calendar
from appointment_bot.calendar_colors import (
    BOOKING_COLOR_ID,
    DEFAULT_COLOR,
    FREE_COLOR_PROPERTY,
    remember_free_color,
    restored_color,
)
from appointment_bot.rescheduling import RescheduleService, _matches, owned, private


async def selected_slot(scenario, event_id):
    """Read the real partial-response projection, not a hand-built slot dict."""
    date = scenario.calendar.events[event_id]["start"]["dateTime"].split("T")[0]
    slots = await calendar.get_free_slots(date)
    return next(slot for slot in slots if slot["event_id"] == event_id)


def add_coloured_slot(scenario, event_id, *, days, colour):
    scenario.calendar.add_slot(event_id, days=days)
    if colour is not None:
        scenario.calendar.events[event_id]["colorId"] = colour


@pytest.mark.parametrize("colour,stored", [
    (None, "default"), ("", "default"), ("invalid", "default"),
    ("4", "4"), ("9", "9"),
])
def test_free_colour_metadata_normalizes_default_and_explicit_colours(colour, stored):
    assert BOOKING_COLOR_ID == "4"
    assert remember_free_color(colour) == stored
    event = {"extendedProperties": {"private": {FREE_COLOR_PROPERTY: stored}}}
    assert restored_color(event) == ({} if stored == DEFAULT_COLOR else {"colorId": stored})


@pytest.mark.asyncio
@pytest.mark.parametrize("original_colour", [None, "9"])
@pytest.mark.parametrize("recurring_rule", [None, 17])
async def test_booking_and_cancellation_restore_the_selected_slots_colour(
    booking_scenario, original_colour, recurring_rule,
):
    scenario = booking_scenario
    add_coloured_slot(scenario, "session", days=2, colour=original_colour)
    slot = await selected_slot(scenario, "session")
    assert slot.get("color_id") == original_colour
    if original_colour is None:
        assert "color_id" not in slot

    await scenario.booking.book_appointment(
        101, "Synthetic client", None, slot,
        recurring_subscription_id=recurring_rule,
    )
    booked = scenario.calendar.events["session"]
    assert booked["colorId"] == "4"
    assert private(booked)[FREE_COLOR_PROPERTY] == (original_colour or DEFAULT_COLOR)
    assert private(booked)["booking_origin"] == ("recurring" if recurring_rule else "manual")

    assert await scenario.booking.cancel_appointment("session", 101)
    released = scenario.calendar.events["session"]
    assert released["summary"] == scenario.calendar.free_summary
    assert released.get("colorId") == original_colour
    assert not owned(released, 101)
    assert FREE_COLOR_PROPERTY not in private(released)
    assert len(scenario.calendar.writes) == 2


@pytest.mark.asyncio
async def test_cancellation_of_legacy_booking_uses_calendar_default(booking_scenario):
    scenario = booking_scenario
    add_coloured_slot(scenario, "legacy", days=2, colour=None)
    await scenario.booking.book_appointment(
        101, "Synthetic client", None, await selected_slot(scenario, "legacy"),
    )
    private(scenario.calendar.events["legacy"]).pop(FREE_COLOR_PROPERTY)

    assert await scenario.booking.cancel_appointment("legacy", 101)
    assert "colorId" not in scenario.calendar.events["legacy"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_colour", [None, "9"])
async def test_transfer_restores_source_colour_and_remembers_destination_colour(
    booking_scenario, target_colour,
):
    scenario = booking_scenario
    add_coloured_slot(scenario, "source", days=2, colour="2")
    add_coloured_slot(scenario, "target", days=3, colour=target_colour)
    await scenario.booking.book_appointment(
        101, "Synthetic client", None, await selected_slot(scenario, "source"),
    )

    result = await scenario.reschedule.start(
        101, deepcopy(scenario.calendar.events["source"]),
        await selected_slot(scenario, "target"),
    )

    assert result.status == "success"
    assert scenario.calendar.events["source"]["colorId"] == "2"
    target = scenario.calendar.events["target"]
    assert target["colorId"] == "4"
    assert private(target)[FREE_COLOR_PROPERTY] == (target_colour or DEFAULT_COLOR)
    assert await scenario.booking.cancel_appointment("target", 101)
    assert scenario.calendar.events["target"].get("colorId") == target_colour


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted_event", ["source", "target"])
async def test_transfer_restart_preserves_colours_without_repeating_writes(
    booking_scenario, interrupted_event,
):
    scenario = booking_scenario
    add_coloured_slot(scenario, "source", days=2, colour="2")
    add_coloured_slot(scenario, "target", days=3, colour="9")
    await scenario.booking.book_appointment(
        101, "Synthetic client", None, await selected_slot(scenario, "source"),
    )
    scenario.calendar.writes.clear()
    scenario.calendar.interrupt_after_write_id = interrupted_event

    with pytest.raises(asyncio.CancelledError):
        await scenario.reschedule.start(
            101, deepcopy(scenario.calendar.events["source"]),
            await selected_slot(scenario, "target"),
        )

    result = await RescheduleService(scenario.db).resume(101)
    assert result.status == "success"
    assert [event_id for event_id, _ in scenario.calendar.writes] == ["target", "source"]
    assert scenario.calendar.events["source"]["colorId"] == "2"
    assert scenario.calendar.events["target"]["colorId"] == "4"
    assert private(scenario.calendar.events["target"])[FREE_COLOR_PROPERTY] == "9"


@pytest.mark.asyncio
@pytest.mark.parametrize("target_colour", [None, "9"])
async def test_interrupted_rollback_restores_target_colour_and_preserves_source_edit(
    booking_scenario, target_colour,
):
    scenario = booking_scenario
    add_coloured_slot(scenario, "source", days=2, colour="2")
    add_coloured_slot(scenario, "target", days=3, colour=target_colour)
    await scenario.booking.book_appointment(
        101, "Synthetic client", None, await selected_slot(scenario, "source"),
    )
    scenario.calendar.writes.clear()

    async def edit_source_before_release(event_id, body):
        if event_id == "source":
            scenario.calendar.before_write = None
            scenario.calendar.events["source"].update(
                etag='"external-edit"', description="Synthetic therapist edit", colorId="6",
            )
            raise asyncio.CancelledError("Interrupted before releasing modified source")

    scenario.calendar.before_write = edit_source_before_release
    with pytest.raises(asyncio.CancelledError):
        await scenario.reschedule.start(
            101, deepcopy(scenario.calendar.events["source"]),
            await selected_slot(scenario, "target"),
        )
    scenario.calendar.interrupt_after_write_id = "target"
    with pytest.raises(asyncio.CancelledError):
        await RescheduleService(scenario.db).resume(101)

    result = await RescheduleService(scenario.db).resume(101)
    assert result.status == "unchanged"
    assert [event_id for event_id, _ in scenario.calendar.writes] == ["target", "target"]
    assert scenario.calendar.events["target"].get("colorId") == target_colour
    assert not owned(scenario.calendar.events["target"], 101)
    assert owned(scenario.calendar.events["source"], 101)
    assert scenario.calendar.events["source"]["colorId"] == "6"
    assert scenario.calendar.events["source"]["description"] == "Synthetic therapist edit"


@pytest.mark.asyncio
@pytest.mark.parametrize("returned_colour", ["4", "9"])
async def test_lost_booking_response_requires_the_expected_flamingo_colour(
    booking_scenario, monkeypatch, returned_colour,
):
    scenario = booking_scenario
    add_coloured_slot(scenario, "session", days=2, colour="2")
    slot = await selected_slot(scenario, "session")

    async def lose_write_response(request):
        response = await scenario.calendar.handle(request)
        if request.method == "PUT":
            scenario.calendar.events["session"]["colorId"] = returned_colour
            raise httpx.ReadTimeout("Synthetic response loss", request=request)
        return response

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lose_write_response), trust_env=False,
    ) as client:
        monkeypatch.setattr(google_calendar_client, "get_http_client", lambda: client)
        if returned_colour == "4":
            assert await scenario.booking.book_appointment(101, "Synthetic client", None, slot)
        else:
            with pytest.raises(calendar.CalendarWriteUncertainError):
                await scenario.booking.book_appointment(101, "Synthetic client", None, slot)
    assert len(scenario.calendar.writes) == 1


def test_reschedule_colour_check_preserves_legacy_body_compatibility():
    body = {
        "summary": "Synthetic session",
        "start": {"dateTime": "2030-01-01T12:00:00+03:00"},
        "end": {"dateTime": "2030-01-01T13:00:00+03:00"},
    }
    actual = {**body, "colorId": "9"}
    assert _matches(actual, body)
    assert not _matches(actual, {**body, "colorId": "4"})
    assert _matches(actual, {**body, "colorId": "9"})
