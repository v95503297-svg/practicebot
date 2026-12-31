"""Synthetic errors must not leak Calendar URLs or OAuth details via logging."""

import asyncio
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from appointment_bot import google_calendar_client as client


PRIVATE_URL = "https://example.invalid/SYNTHETIC_PRIVATE_CALENDAR/events?privateExtendedProperty=SYNTHETIC_OWNER"
PRIVATE_BODY = "SYNTHETIC_PRIVATE_EVENT_BODY"
PRIVATE_CREDENTIAL = "SYNTHETIC_PRIVATE_CREDENTIAL_DETAIL"


def _status_error(status):
    request = httpx.Request("PUT", PRIVATE_URL, content=PRIVATE_BODY)
    response = httpx.Response(status, request=request, text=PRIVATE_BODY)
    return httpx.HTTPStatusError(f"Provider error: {PRIVATE_URL} {PRIVATE_BODY}", request=request, response=response)


def _assert_private_values_absent(caplog, caught):
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    for marker in ("SYNTHETIC_PRIVATE_CALENDAR", "SYNTHETIC_OWNER", PRIVATE_BODY, PRIVATE_CREDENTIAL):
        assert marker not in caplog.text
        assert marker not in rendered
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


@pytest.mark.parametrize("status, expected_type", [
    (409, client.CalendarConflictError), (410, client.CalendarConflictError), (412, client.CalendarConflictError),
    (404, client.CalendarUnavailableError), (429, client.CalendarUnavailableError), (503, client.CalendarUnavailableError),
])
def test_calendar_error_keeps_classification_without_logging_payload_or_chained_error(caplog, status, expected_type):
    with pytest.raises(expected_type) as caught:
        try:
            raise _status_error(status)
        except httpx.HTTPError as error:
            client.raise_calendar_error("проверка события", error)
    assert str(status) in caplog.text
    assert "HTTPStatusError" in caplog.text
    _assert_private_values_absent(caplog, caught)


def test_custom_conflict_statuses_are_preserved(caplog):
    with pytest.raises(client.CalendarConflictError) as caught:
        client.raise_calendar_error("обновление события", _status_error(404), frozenset({404, 412}))
    _assert_private_values_absent(caplog, caught)


@pytest.mark.parametrize("error", [
    _status_error(503), httpx.ReadTimeout(f"{PRIVATE_URL} {PRIVATE_BODY}"),
])
def test_uncertain_write_drops_sensitive_traceback_and_keeps_uncertain_type(caplog, error):
    assert client.is_uncertain_write_error(error)
    with pytest.raises(client.CalendarWriteUncertainError) as caught:
        client.raise_uncertain_write("обновление события", error)
    assert type(error).__name__ in caplog.text
    _assert_private_values_absent(caplog, caught)


def test_credential_loader_failure_does_not_log_google_exception_details(mocker, caplog):
    mocker.patch.object(client, "CREDENTIALS", None)
    path = SimpleNamespace(is_file=lambda: True)
    mocker.patch.object(client, "SERVICE_ACCOUNT_FILE_PATH", path)
    loader = mocker.patch.object(client.service_account.Credentials, "from_service_account_file",
                               side_effect=ValueError(PRIVATE_CREDENTIAL))
    with pytest.raises(client.CalendarUnavailableError) as caught:
        client.initialize_credentials()
    loader.assert_called_once_with(path, scopes=client.GOOGLE_CALENDAR_SCOPES)
    assert "ValueError" in caplog.text
    assert client.CREDENTIALS is None
    _assert_private_values_absent(caplog, caught)


@pytest.mark.asyncio
async def test_token_refresh_failure_does_not_log_google_exception_details(mocker, caplog):
    credentials = SimpleNamespace(valid=False, token=None, refresh=Mock(side_effect=RuntimeError(PRIVATE_CREDENTIAL)))
    mocker.patch.object(client, "CREDENTIALS", credentials)
    mocker.patch.object(client, "_TOKEN_REFRESH_LOCK", asyncio.Lock())
    request = mocker.patch.object(client, "Request", return_value=object())
    with pytest.raises(client.CalendarUnavailableError) as caught:
        await client.get_valid_token()
    credentials.refresh.assert_called_once_with(request.return_value)
    assert "RuntimeError" in caplog.text
    _assert_private_values_absent(caplog, caught)


@pytest.mark.asyncio
@pytest.mark.parametrize("method, attempts", [("get", 3), ("put", 1), ("post", 1), ("delete", 1)])
async def test_privacy_fix_preserves_read_retry_and_single_attempt_writes(mocker, caplog, method, attempts):
    response = httpx.Response(503, request=httpx.Request(method.upper(), PRIVATE_URL), text=PRIVATE_BODY)
    transport = SimpleNamespace(**{method: AsyncMock(return_value=response)})
    mocker.patch.object(client.asyncio, "sleep", new_callable=AsyncMock)
    assert await client.request_with_retry(transport, method, PRIVATE_URL) is response
    assert getattr(transport, method).await_count == attempts
    for marker in ("SYNTHETIC_PRIVATE_CALENDAR", "SYNTHETIC_OWNER", PRIVATE_BODY):
        assert marker not in caplog.text


@pytest.mark.parametrize("status, uncertain", [(409, False), (412, False), (429, False), (500, True), (503, True)])
def test_uncertain_write_classification_does_not_change(status, uncertain):
    assert client.is_uncertain_write_error(_status_error(status)) is uncertain
