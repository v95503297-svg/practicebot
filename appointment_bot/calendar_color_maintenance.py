"""Bounded, opt-in recoloring of future appointments with verified bot ownership.

This is operator maintenance, not a scheduled job. It never loads the database;
the caller must exclude clients with pending transfers or unfinished pauses and
coordinate the run with booking jobs. A preview is read-only. The date horizon
and event cap are deliberate safety limits, not a claim to scan all future dates.
"""

import datetime as dt
import inspect
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import httpx

from . import google_calendar_client as calendar_client
from . import google_calendar_gateway as gateway
from .calendar_colors import BOOKING_COLOR_ID, FREE_COLOR_PROPERTY, remember_free_color
from .calendar_event_types import appointment_source, event_interval

_LIST_FIELDS = (
    "nextPageToken,items(id,etag,status,summary,start,end,colorId,extendedProperties/private)"
)


def _private(event: dict[str, Any]) -> dict[str, str] | None:
    extended = event.get("extendedProperties", {})
    if not isinstance(extended, dict):
        return None
    private = extended.get("private", {})
    if not isinstance(private, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in private.items()
    ):
        return None
    return private


def _eligible(event: Any, now: dt.datetime, end: dt.datetime) -> bool:
    if not isinstance(event, dict):
        return False
    private = _private(event)
    times = event_interval(event.get("start"), event.get("end"))
    chat_id = (private or {}).get("telegram_chat_id", "")
    return bool(
        isinstance(event.get("id"), str) and event["id"]
        and isinstance(event.get("etag"), str) and event["etag"]
        and event.get("status") != "cancelled"
        and appointment_source(event.get("summary")) == "bot"
        and chat_id.isascii() and chat_id.isdecimal() and int(chat_id) > 0
        and private.get("booking_origin") in {"manual", "recurring"}
        and times and now < times[0] < end
    )


def _same_appointment(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    return all(actual.get(key) == expected.get(key) for key in ("id", "summary", "start", "end"))


def _confirmed(actual, expected, body, now, end) -> bool:
    return bool(
        _eligible(actual, now, end)
        and _same_appointment(actual, expected)
        and actual.get("colorId") == BOOKING_COLOR_ID
        and all(_private(actual).get(key) == value
                for key, value in body["extendedProperties"]["private"].items())
    )


async def _read_confirmation(event, body, now, end) -> bool:
    try:
        current = await gateway.get_event(event["id"])
    except (calendar_client.CalendarServiceError, httpx.HTTPError, ValueError, TypeError):
        return False
    return _confirmed(current, event, body, now, end)


async def _patch_color(event, body, now, end) -> str:
    """One conditional PATCH; an ambiguous result permits a read, never a replay."""
    try:
        token = await calendar_client.get_valid_token()
    except calendar_client.CalendarServiceError:
        return "errors"
    try:
        response = await calendar_client.request_with_retry(
            calendar_client.get_http_client(), "patch", calendar_client.events_url(event["id"]),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                     "If-Match": event["etag"]},
            params={"sendUpdates": "none"},
            json=body,
        )
        response.raise_for_status()
        if _confirmed(response.json(), event, body, now, end):
            return "changed"
    except httpx.HTTPError as exc:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {404, 409, 410, 412}:
            return "conflicts"
        if not calendar_client.is_uncertain_write_error(exc):
            return "errors"
    except (ValueError, TypeError):
        # A successful HTTP response with an unusable body can still be a write.
        pass
    return "changed" if await _read_confirmation(event, body, now, end) else "uncertain"


async def recolor_future_bot_events(
    *,
    apply: bool = False,
    now: dt.datetime | None = None,
    horizon_days: int = 365,
    max_events: int = 500,
    excluded_chat_ids: Iterable[int | str] = (),
    excluded_event_ids: Iterable[str] = (),
    is_busy: Callable[[int], bool | Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Preview/apply Flamingo with no client data in the returned aggregate report.

    The complete paginated, sparse listing is read before any writes. If its
    size exceeds ``max_events``, nothing changes. Only events strictly after
    ``now`` and before the reported horizon are considered, and each is fetched
    again with its original ETag before PATCH. All other event fields are left
    untouched. Callers must inspect ``status``, ``errors`` and ``uncertain``;
    a completed pass does not mean every candidate could safely be changed.
    """
    if type(apply) is not bool:
        raise ValueError("apply must be a boolean")
    if type(horizon_days) is not int or not 1 <= horizon_days <= 3660:
        raise ValueError("horizon_days must be between 1 and 3660")
    if type(max_events) is not int or not 1 <= max_events <= 500:
        raise ValueError("max_events must be between 1 and 500")
    started_at = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(started_at, dt.datetime) or started_at.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    end = started_at + dt.timedelta(days=horizon_days)
    excluded_clients = {str(value) for value in excluded_chat_ids}
    excluded_events = set(excluded_event_ids)
    report = dict(status="applied" if apply else "preview", apply=apply,
                  start=started_at.isoformat(), end=end.isoformat(), horizon_days=horizon_days,
                  scanned=0, candidates=0, would_change=0, changed=0, already=0,
                  skipped=0, busy=0, conflicts=0, uncertain=0, errors=0)
    try:
        events = await gateway.list_events(
            {"timeMin": started_at.isoformat(), "timeMax": end.isoformat(),
             "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
             "q": "Клиент записан",
             "maxResults": min(max_events + 1, 500), "fields": _LIST_FIELDS},
            operation="проверка цвета будущих записей бота",
        )
    except (calendar_client.CalendarServiceError, httpx.HTTPError, ValueError, TypeError):
        report.update(status="read_failed", errors=1)
        return report
    report["scanned"] = len(events)
    if len(events) > max_events:
        report["status"] = "limit_exceeded"
        return report
    seen = set()
    for listed in events:
        current_time = max(started_at, dt.datetime.now(dt.timezone.utc))
        if not _eligible(listed, current_time, end) or listed["id"] in seen:
            report["skipped"] += 1
            continue
        seen.add(listed["id"])
        if _private(listed)["telegram_chat_id"] in excluded_clients or listed["id"] in excluded_events:
            report["busy"] += 1
            continue
        report["candidates"] += 1
        try:
            event = await gateway.get_event(listed["id"])
        except (calendar_client.CalendarServiceError, httpx.HTTPError, ValueError, TypeError):
            report["errors"] += 1
            continue
        current_time = max(started_at, dt.datetime.now(dt.timezone.utc))
        if not _eligible(event, current_time, end):
            report["skipped"] += 1
            continue
        if (event["etag"] != listed["etag"] or not _same_appointment(event, listed)
                or _private(event) != _private(listed)):
            report["conflicts"] += 1
            continue
        if is_busy is not None:
            try:
                busy = is_busy(int(_private(event)["telegram_chat_id"]))
                if inspect.isawaitable(busy):
                    busy = await busy
                if type(busy) is not bool:
                    raise ValueError("is_busy must return a boolean")
            except Exception:
                report["errors"] += 1
                continue
            if busy:
                report["busy"] += 1
                continue
        if event.get("colorId") == BOOKING_COLOR_ID:
            report["already"] += 1
            continue
        private = dict(_private(event))
        private.setdefault(FREE_COLOR_PROPERTY, remember_free_color(event.get("colorId")))
        body = {"colorId": BOOKING_COLOR_ID, "extendedProperties": {"private": private}}
        if not apply:
            report["would_change"] += 1
            continue
        report[await _patch_color(event, body, current_time, end)] += 1
    if report["uncertain"] or report["errors"]:
        report["status"] = "needs_attention"
    return report
