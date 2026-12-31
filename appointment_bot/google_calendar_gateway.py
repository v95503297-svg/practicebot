"""Low-level operations on Google Calendar event resources."""

import datetime
import logging
from typing import Any, Callable

import httpx

from .config import DEFAULT_TIMEZONE
from . import google_calendar_client as calendar_client
from .google_calendar_client import (
    CalendarConflictError,
    CalendarServiceError,
    CalendarUnavailableError,
    CalendarWriteUncertainError,
)


logger = logging.getLogger(__name__)

_INVALID_EVENT_LIST_MESSAGE = "Не удалось прочитать список событий календаря. Попробуйте позже."


def _event_payload(response, expected_id=None):
    """An HTTP success without an event object is not a usable confirmation."""
    payload = response.json()
    if (not isinstance(payload, dict) or not isinstance(payload.get("id"), str) or not payload["id"]
            or (expected_id is not None and payload["id"] != expected_id)):
        raise ValueError("Calendar response has no matching event identity")
    return payload


async def list_events(
    params: dict[str, Any],
    *,
    operation: str = "получение событий",
    max_pages: int | None = None,
    require_full_access: bool = False,
) -> list[dict[str, Any]]:
    """Read all pages; optionally require visibility of private event details.

    This checks the existing Calendar role, never grants access or performs writes.
    Other callers keep their existing partial-field contract by default.
    """
    if max_pages is not None and (type(max_pages) is not int or max_pages < 1):
        raise ValueError("Лимит страниц должен быть положительным целым числом.")
    if type(require_full_access) is not bool:
        raise ValueError("Проверка полного доступа должна быть логическим значением.")
    access_token = await calendar_client.get_valid_token()
    headers = {"Authorization": f"Bearer {access_token}"}
    request_params = dict(params)
    if require_full_access and request_params.get("fields"):
        request_params["fields"] = "kind,accessRole," + request_params["fields"]
    request_params.setdefault("maxResults", 2500)
    seen_page_tokens: set[str] = set()
    initial_page_token = request_params.get("pageToken")
    if initial_page_token is not None and initial_page_token != "":
        if not isinstance(initial_page_token, str):
            raise CalendarServiceError(_INVALID_EVENT_LIST_MESSAGE)
        seen_page_tokens.add(initial_page_token)
    events: list[dict[str, Any]] = []
    pages = 0
    http_client = calendar_client.get_http_client()

    try:
        while True:
            response = await calendar_client.request_with_retry(
                http_client,
                "get",
                calendar_client.events_url(),
                headers=headers,
                params=request_params,
            )
            response.raise_for_status()
            try:
                payload = response.json()
            except ValueError:
                raise CalendarServiceError(_INVALID_EVENT_LIST_MESSAGE) from None
            if not isinstance(payload, dict):
                raise CalendarServiceError(_INVALID_EVENT_LIST_MESSAGE)
            if require_full_access and (payload.get("kind") != "calendar#events"
                    or payload.get("accessRole") not in ("owner", "writer")):
                # Reader roles may conceal private details, even with HTTP 200.
                # Do not publish partial/empty statistics as a complete history.
                raise CalendarServiceError(_INVALID_EVENT_LIST_MESSAGE)
            page_events = payload.get("items", [])
            if not isinstance(page_events, list) or any(
                not isinstance(event, dict) for event in page_events
            ):
                raise CalendarServiceError(_INVALID_EVENT_LIST_MESSAGE)
            events.extend(page_events)
            pages += 1

            next_page_token = payload.get("nextPageToken")
            if next_page_token is None or next_page_token == "":
                return events
            if max_pages is not None and pages >= max_pages:
                raise CalendarServiceError(_INVALID_EVENT_LIST_MESSAGE)
            # A malformed/looping continuation must not publish a partial
            # availability list or hold the single update loop forever.
            if not isinstance(next_page_token, str) or next_page_token in seen_page_tokens:
                raise CalendarServiceError(_INVALID_EVENT_LIST_MESSAGE)
            seen_page_tokens.add(next_page_token)
            request_params["pageToken"] = next_page_token
    except httpx.HTTPError as e:
        calendar_client.raise_calendar_error(operation, e)


async def check_calendar_access() -> bool:
    """Выполняет лёгкий запрос для проверки доступа к рабочему календарю."""
    params = {
        "timeMin": datetime.datetime.now(DEFAULT_TIMEZONE).isoformat(),
        "singleEvents": True,
        "maxResults": 1,
        "fields": "items(id)",
    }
    await list_events(params, operation="проверка доступности календаря")
    return True


async def get_event(event_id: str) -> dict[str, Any] | None:
    """Получает одно событие по ID."""
    access_token = await calendar_client.get_valid_token()
    headers = {"Authorization": f"Bearer {access_token}"}

    try:
        response = await calendar_client.request_with_retry(
            calendar_client.get_http_client(),
            "get",
            calendar_client.events_url(event_id),
            headers=headers,
        )
        response.raise_for_status()
        return _event_payload(response, event_id)
    except (ValueError, TypeError):
        raise CalendarUnavailableError("Не удалось прочитать событие календаря.") from None
    except httpx.HTTPError as e:
        if (
            isinstance(e, httpx.HTTPStatusError)
            and e.response.status_code in {404, 410}
        ):
            logger.warning("Событие %s не найдено.", event_id)
            return None
        calendar_client.raise_calendar_error("получение события", e)


async def create_event(event_body: dict[str, Any]) -> dict[str, Any]:
    """Создаёт новое событие без небезопасного автоматического повтора."""
    access_token = await calendar_client.get_valid_token()
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    try:
        response = await calendar_client.request_with_retry(
            calendar_client.get_http_client(),
            "post",
            calendar_client.events_url(),
            headers=headers,
            json=event_body,
        )
        response.raise_for_status()
        created_event = _event_payload(response)
        logger.info("Событие %s успешно создано.", created_event.get("id"))
        return created_event
    except (ValueError, TypeError):
        # The POST may already have succeeded. Never replay it on a bad body.
        raise CalendarWriteUncertainError("Не удалось подтвердить создание события календаря.") from None
    except httpx.HTTPError as e:
        if calendar_client.is_uncertain_write_error(e):
            calendar_client.raise_uncertain_write("создание события", e)
        calendar_client.raise_calendar_error("создание события", e)


async def update_event(
    event_id: str,
    event_body: dict[str, Any],
    expected_etag: str,
    *,
    before_write: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Атомарно заменяет событие, только если его ETag не изменился."""
    if not expected_etag:
        raise CalendarConflictError(
            "У события отсутствует версия ETag. Обновите список слотов."
        )

    access_token = await calendar_client.get_valid_token()
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "If-Match": expected_etag,
    }
    # Token refresh can yield for seconds. Revalidate time-sensitive authority
    # afterwards, outside the HTTP error boundary: no request was attempted yet.
    if before_write is not None:
        before_write()

    try:
        response = await calendar_client.request_with_retry(
            calendar_client.get_http_client(),
            "put",
            calendar_client.events_url(event_id),
            headers=headers,
            json=event_body,
        )
        response.raise_for_status()
        updated_event = _event_payload(response, event_id)
        logger.info("Событие %s успешно обновлено.", event_id)
        return updated_event
    except (ValueError, TypeError):
        confirmed_event = await _confirm_event_update(event_id, event_body)
        if confirmed_event is not None:
            return confirmed_event
        raise CalendarWriteUncertainError("Не удалось подтвердить изменение события календаря.") from None
    except httpx.HTTPError as e:
        if calendar_client.is_uncertain_write_error(e):
            confirmed_event = await _confirm_event_update(event_id, event_body)
            if confirmed_event is not None:
                logger.warning(
                    "Обновление события %s подтверждено повторной проверкой.",
                    event_id,
                )
                return confirmed_event
            calendar_client.raise_uncertain_write("обновление события", e)
        calendar_client.raise_calendar_error(
            "обновление события",
            e,
            conflict_statuses=frozenset({404, 409, 410, 412}),
        )


async def delete_event(event_id: str, expected_etag: str | None = None) -> bool:
    """Удаляет событие из календаря по его ID."""
    access_token = await calendar_client.get_valid_token()
    headers = {"Authorization": f"Bearer {access_token}"}
    if expected_etag:
        headers["If-Match"] = expected_etag

    try:
        response = await calendar_client.request_with_retry(
            calendar_client.get_http_client(),
            "delete",
            calendar_client.events_url(event_id),
            headers=headers,
        )
        if response.status_code in {404, 410}:
            logger.warning("Событие %s уже было удалено.", event_id)
            return False
        if response.status_code not in {200, 204}:
            response.raise_for_status()
        logger.info("Событие %s успешно удалено.", event_id)
        return True
    except httpx.HTTPError as e:
        if calendar_client.is_uncertain_write_error(e):
            try:
                current_event = await get_event(event_id)
            except CalendarServiceError:
                calendar_client.raise_uncertain_write("удаление события", e)
            if current_event is None:
                logger.warning(
                    "Удаление события %s подтверждено повторной проверкой.",
                    event_id,
                )
                return True
            calendar_client.raise_uncertain_write("удаление события", e)
        calendar_client.raise_calendar_error("удаление события", e)


def _contains_expected_values(actual: Any, expected: Any) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _contains_expected_values(actual[key], value)
            for key, value in expected.items()
        )
    return actual == expected


async def _confirm_event_update(
    event_id: str,
    event_body: dict[str, Any],
) -> dict[str, Any] | None:
    try:
        current_event = await get_event(event_id)
    except CalendarServiceError:
        return None
    if current_event and _contains_expected_values(current_event, event_body):
        return current_event
    return None
