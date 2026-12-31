"""Offline guards for opt-in recoloring; never load credentials or real events."""

from copy import deepcopy
import datetime as dt
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from appointment_bot import calendar_color_maintenance as maintenance
from appointment_bot.calendar_colors import BOOKING_COLOR_ID, FREE_COLOR_PROPERTY


NOW = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)


def appointment(**overrides):
    event = {
        "id": "synthetic-event", "etag": '"version-1"', "status": "confirmed",
        "summary": "Клиент записан: Synthetic client", "colorId": "8",
        "start": {"dateTime": "2030-01-02T12:00:00+00:00"},
        "end": {"dateTime": "2030-01-02T13:00:00+00:00"},
        "description": "Synthetic private description", "location": "Do not change",
        "attendees": [{"email": "synthetic@example.invalid"}],
        "extendedProperties": {
            "private": {"telegram_chat_id": "1002", "booking_origin": "manual", "other": "keep"},
            "shared": {"external": "keep"},
        },
    }
    event.update(overrides)
    return event


@pytest.fixture
def fake(mocker):
    state = {"event": appointment()}
    listing = mocker.patch.object(maintenance.gateway, "list_events", new_callable=AsyncMock)
    listing.side_effect = lambda *args, **kwargs: [deepcopy(state["event"])]
    getter = mocker.patch.object(maintenance.gateway, "get_event", new_callable=AsyncMock)
    getter.side_effect = lambda event_id: deepcopy(state["event"])
    token = mocker.patch.object(maintenance.calendar_client, "get_valid_token", new_callable=AsyncMock,
                               return_value="synthetic-token")
    client = MagicMock()

    async def patch(url, *, headers, params, json):
        current = state["event"]
        assert headers["If-Match"] == current["etag"]
        current["colorId"] = json["colorId"]
        current["extendedProperties"]["private"] = deepcopy(json["extendedProperties"]["private"])
        current["etag"] = '"version-2"'
        return httpx.Response(200, request=httpx.Request("PATCH", url), json=deepcopy(current))

    client.patch = AsyncMock(side_effect=patch)
    mocker.patch.object(maintenance.calendar_client, "get_http_client", return_value=client)
    return state, listing, getter, client.patch, token


@pytest.mark.asyncio
async def test_preview_is_sparse_bounded_read_only(fake):
    state, listing, getter, patch, token = fake
    report = await maintenance.recolor_future_bot_events(now=NOW)
    assert report["status"] == "preview"
    assert report["candidates"] == report["would_change"] == 1
    assert report["changed"] == 0
    patch.assert_not_awaited()
    token.assert_not_awaited()
    getter.assert_awaited_once()
    params = listing.await_args.args[0]
    assert params["timeMin"] == NOW.isoformat()
    assert params["timeMax"] == (NOW + dt.timedelta(days=365)).isoformat()
    assert params["singleEvents"] is True
    assert params["q"] == "Клиент записан"
    assert "nextPageToken" in params["fields"]
    assert "description" not in params["fields"]
    assert "attendees" not in params["fields"]
    assert "synthetic" not in str(report).lower()
    assert "1002" not in str(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["manual", "recurring"])
async def test_patch_only_color_and_merged_private_properties(fake, origin):
    state, _, _, patch, _ = fake
    state["event"]["extendedProperties"]["private"]["booking_origin"] = origin
    original = deepcopy(state["event"])
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["status"] == "applied"
    assert report["changed"] == 1
    patch.assert_awaited_once()
    kwargs = patch.await_args.kwargs
    assert kwargs["headers"]["If-Match"] == original["etag"]
    assert kwargs["params"] == {"sendUpdates": "none"}
    assert kwargs["json"] == {
        "colorId": BOOKING_COLOR_ID,
        "extendedProperties": {"private": {**original["extendedProperties"]["private"],
                                           FREE_COLOR_PROPERTY: "8"}},
    }
    for key in ("summary", "description", "start", "end", "location", "attendees"):
        assert state["event"][key] == original[key]
    assert state["event"]["extendedProperties"]["shared"] == original["extendedProperties"]["shared"]


@pytest.mark.asyncio
@pytest.mark.parametrize("original_color, remembered", [(None, "default"), ("invalid", "default"), ("11", "11")])
async def test_remembers_original_or_default_color(fake, original_color, remembered):
    state, _, _, _, _ = fake
    state["event"]["colorId"] = original_color
    await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert state["event"]["extendedProperties"]["private"][FREE_COLOR_PROPERTY] == remembered


@pytest.mark.asyncio
async def test_existing_saved_free_color_is_never_overwritten(fake):
    state, _, _, _, _ = fake
    state["event"]["extendedProperties"]["private"][FREE_COLOR_PROPERTY] = "3"
    await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert state["event"]["extendedProperties"]["private"][FREE_COLOR_PROPERTY] == "3"


@pytest.mark.asyncio
async def test_already_flamingo_and_rerun_are_noops(fake):
    _, _, _, patch, _ = fake
    await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    patch.reset_mock()
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["already"] == 1
    assert report["changed"] == 0
    patch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"summary": "Alter: Synthetic client"},
    {"summary": "Свободное время"},
    {"status": "cancelled"},
    {"etag": ""},
    {"id": ""},
    {"extendedProperties": {}},
    {"extendedProperties": {"private": {"telegram_chat_id": "1002", "booking_origin": "unknown"}}},
    {"extendedProperties": {"private": {"telegram_chat_id": "invalid", "booking_origin": "manual"}}},
    {"extendedProperties": {"private": {"telegram_chat_id": "-1002", "booking_origin": "manual"}}},
    {"extendedProperties": {"private": {"telegram_chat_id": "１００２", "booking_origin": "manual"}}},
    {"extendedProperties": {"private": None}},
    {"start": {"date": "2030-01-02"}, "end": {"date": "2030-01-03"}},
    {"start": {"dateTime": "2029-12-31T23:30:00+00:00"}, "end": {"dateTime": "2030-01-01T00:30:00+00:00"}},
    {"start": {"dateTime": "2030-01-01T00:00:00+00:00"}},
    {"end": {"dateTime": "2030-01-02T11:00:00+00:00"}},
    {"start": {"dateTime": "2031-01-02T12:00:00+00:00"}, "end": {"dateTime": "2031-01-02T13:00:00+00:00"}},
])
async def test_non_owned_or_non_future_or_malformed_events_are_untouched(fake, change):
    state, _, getter, patch, _ = fake
    state["event"].update(change)
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["candidates"] == report["changed"] == 0
    assert report["skipped"] == 1
    getter.assert_not_awaited()
    patch.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_aborts_entire_pass_before_any_write(fake):
    _, listing, getter, patch, _ = fake
    listing.side_effect = None
    listing.return_value = [appointment(id=f"event-{index}") for index in range(3)]
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW, max_events=2)
    assert report["status"] == "limit_exceeded"
    assert report["scanned"] == 3
    getter.assert_not_awaited()
    patch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["client", "event", "sync_callback", "async_callback"])
async def test_pending_work_is_excluded_without_writes(fake, mode):
    _, _, _, patch, _ = fake
    kwargs = {
        "client": {"excluded_chat_ids": [1002]},
        "event": {"excluded_event_ids": ["synthetic-event"]},
        "sync_callback": {"is_busy": lambda chat_id: chat_id == 1002},
        "async_callback": {"is_busy": AsyncMock(return_value=True)},
    }[mode]
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW, **kwargs)
    assert report["busy"] == 1
    assert report["changed"] == 0
    patch.assert_not_awaited()
    if mode == "async_callback":
        kwargs["is_busy"].assert_awaited_once_with(1002)


@pytest.mark.asyncio
async def test_busy_check_failure_is_fail_closed(fake):
    _, _, _, patch, _ = fake
    report = await maintenance.recolor_future_bot_events(
        apply=True, now=NOW, is_busy=MagicMock(side_effect=RuntimeError("private data")))
    assert report["status"] == "needs_attention"
    assert report["errors"] == 1
    assert "private data" not in str(report)
    patch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"etag": '"version-new"'},
    {"summary": "Клиент записан: Different synthetic client"},
    {"start": {"dateTime": "2030-01-02T11:30:00+00:00"}},
    {"extendedProperties": {"private": {"telegram_chat_id": "2002", "booking_origin": "manual"}}},
])
async def test_recheck_rejects_changes_since_listing(fake, change):
    state, _, getter, patch, _ = fake
    reread = {**deepcopy(state["event"]), **change}
    getter.side_effect = None
    getter.return_value = reread
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["conflicts"] == 1
    patch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reread", [None, appointment(summary="Alter: Synthetic client"), appointment(etag="")])
async def test_missing_or_no_longer_owned_reread_is_skipped(fake, reread):
    _, _, getter, patch, _ = fake
    getter.side_effect = None
    getter.return_value = reread
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["skipped"] == 1
    patch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 409, 410, 412, 403, 429])
async def test_http_conflict_or_rejection_never_retries_patch(fake, status):
    _, _, getter, patch, _ = fake
    patch.side_effect = None
    patch.return_value = httpx.Response(status, request=httpx.Request("PATCH", "https://example.invalid/event"))
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["conflicts" if status in {404, 409, 410, 412} else "errors"] == 1
    patch.assert_awaited_once()
    getter.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["timeout", "server_error", "bad_success_body"])
async def test_ambiguous_success_is_confirmed_once_without_repeating_write(fake, kind):
    state, _, getter, patch, _ = fake

    async def apply_then_lose_response(url, **kwargs):
        state["event"]["colorId"] = BOOKING_COLOR_ID
        state["event"]["extendedProperties"]["private"] = deepcopy(kwargs["json"]["extendedProperties"]["private"])
        state["event"]["etag"] = '"version-2"'
        request = httpx.Request("PATCH", url)
        if kind == "timeout":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if kind == "server_error":
            return httpx.Response(503, request=request)
        return httpx.Response(200, content=b"not json", request=request)

    patch.side_effect = apply_then_lose_response
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["changed"] == 1
    assert report["uncertain"] == 0
    patch.assert_awaited_once()
    assert getter.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", ["unchanged", "new_owner", "unavailable"])
async def test_unconfirmed_write_is_reported_without_replaying(fake, readback):
    state, _, getter, patch, _ = fake
    request = httpx.Request("PATCH", "https://example.invalid/event")
    patch.side_effect = httpx.ReadTimeout("synthetic timeout", request=request)
    initial = deepcopy(state["event"])
    after = deepcopy(initial)
    if readback == "new_owner":
        after["colorId"] = BOOKING_COLOR_ID
        after["extendedProperties"]["private"].update({"telegram_chat_id": "3002", FREE_COLOR_PROPERTY: "8"})
    elif readback == "unavailable":
        after = maintenance.calendar_client.CalendarUnavailableError("synthetic unavailable")
    getter.side_effect = [initial, after]
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["status"] == "needs_attention"
    assert report["uncertain"] == 1
    assert report["changed"] == 0
    patch.assert_awaited_once()
    assert getter.await_count == 2


@pytest.mark.asyncio
async def test_list_failure_is_not_reported_as_successful_empty_calendar(fake):
    _, listing, getter, patch, _ = fake
    listing.side_effect = maintenance.calendar_client.CalendarUnavailableError("synthetic unavailable")
    report = await maintenance.recolor_future_bot_events(apply=True, now=NOW)
    assert report["status"] == "read_failed"
    assert report["errors"] == 1
    getter.assert_not_awaited()
    patch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"horizon_days": 0}, {"horizon_days": 3661}, {"max_events": 501},
                                    {"max_events": 0}, {"now": dt.datetime(2030, 1, 1)}, {"apply": "yes"}])
async def test_invalid_limits_or_unaware_clock_cannot_mutate(fake, kwargs):
    _, listing, _, patch, _ = fake
    with pytest.raises(ValueError):
        await maintenance.recolor_future_bot_events(**kwargs)
    listing.assert_not_awaited()
    patch.assert_not_awaited()
