"""Bounded history reads retain the gateway's all-pages-or-error contract."""

import asyncio
import gc
import threading
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from appointment_bot import google_calendar_client as transport
from appointment_bot import google_calendar_gateway as gateway


def pages(mocker, payloads):
    request = httpx.Request("GET", "https://example.invalid/unit-calendar")
    client = SimpleNamespace(get=AsyncMock(side_effect=[
        httpx.Response(200, request=request, json=payload) for payload in payloads
    ]))
    mocker.patch.object(transport, "get_valid_token", new=AsyncMock(return_value="unit-token"))
    mocker.patch.object(transport, "get_http_client", return_value=client)
    return client


@pytest.mark.asyncio
async def test_page_limit_stops_before_extra_request_without_publishing_partial_data(mocker, caplog):
    client = pages(mocker, [
        {"items": [{"id": "one", "summary": "PRIVATE_TITLE"}], "nextPageToken": "PRIVATE_PAGE"},
        {"items": [], "nextPageToken": "PRIVATE_NEXT"},
    ])
    params = {"maxResults": 5}
    with pytest.raises(transport.CalendarServiceError) as caught:
        await gateway.list_events(params, max_pages=2)
    assert client.get.await_count == 2
    assert params == {"maxResults": 5}
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb)) + caplog.text
    assert all(value not in rendered for value in ("PRIVATE_TITLE", "PRIVATE_PAGE", "PRIVATE_NEXT"))


@pytest.mark.asyncio
@pytest.mark.parametrize("max_pages", [None, 2, 3])
async def test_final_page_at_exact_budget_is_complete_and_default_stays_compatible(mocker, max_pages):
    client = pages(mocker, [{"items": [], "nextPageToken": "second"}, {"items": [{"id": "old"}]}])
    assert await gateway.list_events({}, max_pages=max_pages) == [{"id": "old"}]
    assert client.get.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "writer"])
async def test_full_access_read_requests_metadata_without_changing_callers_fields(mocker, role):
    client = pages(mocker, [{"kind": "calendar#events", "accessRole": role}])
    params = {"fields": "nextPageToken,items(id)"}
    assert await gateway.list_events(params, require_full_access=True) == []
    assert client.get.await_args.kwargs["params"]["fields"] == "kind,accessRole,nextPageToken,items(id)"
    assert params == {"fields": "nextPageToken,items(id)"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_page", [
    {}, {"kind": "calendar#events"},
    {"kind": "other", "accessRole": "owner"},
    {"kind": "calendar#events", "accessRole": "reader"},
    {"kind": "calendar#events", "accessRole": "writerWithoutPrivateAccess"},
    {"kind": "calendar#events", "accessRole": "freeBusyReader"},
    {"kind": "calendar#events", "accessRole": []},
])
async def test_incomplete_access_on_later_page_never_returns_partial_statistics(mocker, bad_page):
    client = pages(mocker, [
        {"kind": "calendar#events", "accessRole": "owner", "items": [{"id": "one"}],
         "nextPageToken": "second"}, bad_page,
    ])
    with pytest.raises(transport.CalendarServiceError):
        await gateway.list_events({}, require_full_access=True)
    assert client.get.await_count == 2


@pytest.mark.asyncio
async def test_invalid_access_flag_fails_before_credentials(mocker):
    token = mocker.patch.object(transport, "get_valid_token", new_callable=AsyncMock)
    with pytest.raises(ValueError):
        await gateway.list_events({}, require_full_access="yes")
    token.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [True, False, 0, -1, 1.5, "2"])
async def test_invalid_budget_fails_before_credentials_or_network(mocker, budget):
    token = mocker.patch.object(transport, "get_valid_token", new_callable=AsyncMock)
    with pytest.raises(ValueError):
        await gateway.list_events({}, max_pages=budget)
    token.assert_not_awaited()


@pytest_asyncio.fixture
async def token_worker(mocker):
    """Real token coroutine and real worker thread, no credentials file or API."""
    loop = asyncio.get_running_loop()
    state = SimpleNamespace(entered=asyncio.Event(), release=threading.Event(),
                            calls=0, active=0, maximum=0, error=None, result="synthetic-token")

    class Credentials:
        valid = False
        token = None

        def refresh(self, request):
            state.calls += 1
            state.active += 1
            state.maximum = max(state.maximum, state.active)
            loop.call_soon_threadsafe(state.entered.set)
            try:
                if not state.release.wait(5):
                    raise AssertionError("Synthetic refresh barrier was not released")
                if state.error:
                    raise state.error
                self.valid, self.token = True, state.result
            finally:
                state.active -= 1

    credentials = Credentials()
    mocker.patch.object(transport, "CREDENTIALS", credentials)
    mocker.patch.object(transport, "_TOKEN_REFRESH_LOCK", asyncio.Lock())
    mocker.patch.object(transport, "_TOKEN_REFRESH_TASK", None)
    mocker.patch.object(transport, "Request", return_value=object())
    loader = mocker.patch.object(transport, "initialize_credentials", return_value=credentials)
    try:
        yield state, credentials, loader
    finally:
        state.release.set()
        pending = transport._TOKEN_REFRESH_TASK
        if pending is not None:
            await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), 2)
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_mode", ["cancel", "timeout"])
async def test_cancelled_first_token_waiter_does_not_release_refresh_lock(token_worker, cancel_mode):
    state, _, _ = token_worker
    first = asyncio.create_task(transport.get_valid_token())
    await asyncio.wait_for(state.entered.wait(), 1)
    shared = transport._TOKEN_REFRESH_TASK
    if cancel_mode == "cancel":
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(first, 0.01)
    others = [asyncio.create_task(transport.get_valid_token()) for _ in range(6)]
    await asyncio.sleep(0)
    assert transport._TOKEN_REFRESH_TASK is shared and not shared.done()
    assert transport._TOKEN_REFRESH_LOCK.locked()
    assert state.calls == state.maximum == 1
    state.release.set()
    assert await asyncio.gather(*others) == ["synthetic-token"] * 6
    assert state.calls == state.maximum == 1 and state.active == 0
    assert transport._TOKEN_REFRESH_TASK is None and not transport._TOKEN_REFRESH_LOCK.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_all_token_waiters_cancel_without_orphan_task_or_unretrieved_error(token_worker, caplog, failed):
    state, _, _ = token_worker
    if failed:
        state.error = RuntimeError("SYNTHETIC_PRIVATE_OAUTH")
    loop = asyncio.get_running_loop()
    old_handler, unhandled = loop.get_exception_handler(), []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        waiters = [asyncio.create_task(transport.get_valid_token()) for _ in range(3)]
        await asyncio.wait_for(state.entered.wait(), 1)
        completed = asyncio.Event()
        transport._TOKEN_REFRESH_TASK.add_done_callback(lambda _: completed.set())
        for waiter in waiters:
            waiter.cancel()
        results = await asyncio.gather(*waiters, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        assert transport._TOKEN_REFRESH_LOCK.locked() and state.calls == 1
        state.release.set()
        await asyncio.wait_for(completed.wait(), 1)
        assert transport._TOKEN_REFRESH_TASK is None and not transport._TOKEN_REFRESH_LOCK.locked()
        assert state.active == 0
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
        assert "SYNTHETIC_PRIVATE_OAUTH" not in caplog.text
    finally:
        loop.set_exception_handler(old_handler)


@pytest.mark.asyncio
async def test_concurrent_token_failure_is_shared_and_next_attempt_can_retry(token_worker, caplog):
    state, _, _ = token_worker
    state.error = RuntimeError("SYNTHETIC_PRIVATE_OAUTH")
    waiters = [asyncio.create_task(transport.get_valid_token()) for _ in range(3)]
    await asyncio.wait_for(state.entered.wait(), 1)
    state.release.set()
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(result, transport.CalendarUnavailableError) for result in results)
    assert state.calls == 1 and transport._TOKEN_REFRESH_TASK is None
    assert "SYNTHETIC_PRIVATE_OAUTH" not in caplog.text + "".join(map(str, results))
    state.error = None
    state.entered.clear()
    state.release.clear()
    retry = asyncio.create_task(transport.get_valid_token())
    await asyncio.wait_for(state.entered.wait(), 1)
    state.release.set()
    assert await retry == "synthetic-token"
    assert state.calls == 2 and state.maximum == 1


@pytest.mark.asyncio
async def test_credentials_initialization_stays_single_when_its_waiter_is_cancelled(token_worker, mocker):
    state, credentials, loader = token_worker
    initialized, release_loader = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def initialize():
        loop.call_soon_threadsafe(initialized.set)
        if not release_loader.wait(5):
            raise AssertionError("Synthetic initialization barrier was not released")
        return credentials

    loader.side_effect = initialize
    mocker.patch.object(transport, "CREDENTIALS", None)
    first = asyncio.create_task(transport.get_valid_token())
    try:
        await asyncio.wait_for(initialized.wait(), 1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        next_waiter = asyncio.create_task(transport.get_valid_token())
        await asyncio.sleep(0)
        assert loader.call_count == 1 and transport._TOKEN_REFRESH_LOCK.locked()
        release_loader.set()
        await asyncio.wait_for(state.entered.wait(), 1)
        state.release.set()
        assert await next_waiter == "synthetic-token"
        assert loader.call_count == state.calls == 1
    finally:
        release_loader.set()


@pytest.mark.asyncio
async def test_valid_token_fast_path_does_not_spawn_refresh(token_worker):
    state, credentials, loader = token_worker
    credentials.valid, credentials.token = True, "already-valid"
    assert await transport.get_valid_token() == "already-valid"
    assert state.calls == 0 and transport._TOKEN_REFRESH_TASK is None
    loader.assert_not_called()


@pytest.mark.asyncio
async def test_empty_token_fails_and_clears_shared_task(token_worker):
    state, _, _ = token_worker
    state.result = None
    state.release.set()
    with pytest.raises(transport.CalendarUnavailableError, match="Google не вернул токен"):
        await transport.get_valid_token()
    assert transport._TOKEN_REFRESH_TASK is None and not transport._TOKEN_REFRESH_LOCK.locked()


@pytest.mark.asyncio
async def test_http_shutdown_does_not_wait_for_or_cancel_oauth_worker(token_worker, mocker):
    state, _, _ = token_worker
    http = SimpleNamespace(is_closed=False, aclose=AsyncMock())
    mocker.patch.object(transport, "_HTTP_CLIENT", http)
    waiter = asyncio.create_task(transport.get_valid_token())
    await asyncio.wait_for(state.entered.wait(), 1)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    shared = transport._TOKEN_REFRESH_TASK
    await asyncio.wait_for(transport.close_http_client(), 0.1)
    http.aclose.assert_awaited_once()
    assert not shared.done() and transport._TOKEN_REFRESH_LOCK.locked()
    state.release.set()
    assert await asyncio.shield(shared) == "synthetic-token"
    assert transport._TOKEN_REFRESH_TASK is None and state.active == 0
