import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from telegram import Update
from telegram.error import BadRequest, Conflict, InvalidToken, NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, ExtBot
from telegram.request import HTTPXRequest

from appointment_bot import telegram_polling
from appointment_bot.telegram_polling import PollingBot, PollingFailure, polling_failure


@pytest_asyncio.fixture
async def polling(mocker):
    bot = PollingBot(token="123456:UNIT_TEST_TOKEN")
    clock = SimpleNamespace(now=0.0)
    mocker.patch.object(telegram_polling, "time", SimpleNamespace(monotonic=lambda: clock.now))
    upstream = mocker.patch.object(ExtBot, "get_updates", new_callable=AsyncMock)
    try:
        yield bot, upstream, clock
    finally:
        for request in bot._request:
            await request.shutdown()


async def fail_poll(bot, upstream, error):
    upstream.side_effect = error
    with pytest.raises(type(error)) as caught:
        await bot.get_updates(offset=100, timeout=10, allowed_updates=["message"])
    assert caught.value is error
    return polling_failure(error)


@pytest.mark.asyncio
async def test_polling_tracks_consecutive_failures_from_monotonic_zero(polling):
    bot, upstream, clock = polling
    for timestamp, expected in [(0, False), (60, False), (299.999, False), (300, True)]:
        clock.now = timestamp
        failure = await fail_poll(bot, upstream, NetworkError("sensitive transport detail"))
        assert failure.persistent is expected
        assert failure.duration == timestamp
    assert failure.count == 4
    upstream.assert_awaited_with(offset=100, timeout=10, allowed_updates=["message"])
    assert "sensitive" not in repr(failure)


@pytest.mark.asyncio
@pytest.mark.parametrize("updates", [(), (Update(1),)])
async def test_any_success_resets_outage_and_preserves_updates(polling, updates):
    bot, upstream, clock = polling
    for timestamp in (0, 30, 60):
        clock.now = timestamp
        await fail_poll(bot, upstream, NetworkError("offline"))
    upstream.side_effect = None
    upstream.return_value = updates
    assert await bot.get_updates() is updates
    clock.now = 10000
    failure = await fail_poll(bot, upstream, NetworkError("offline again"))
    assert failure == PollingFailure(True, 1, 0, 10000)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [BadRequest("bad request"), Conflict("conflict"),
                                       InvalidToken("invalid"), RetryAfter(2)])
async def test_non_transport_polling_errors_preserve_ptb_behavior_and_start_own_series(polling, error):
    bot, upstream, clock = polling
    await fail_poll(bot, upstream, NetworkError("offline"))
    assert await fail_poll(bot, upstream, error) == PollingFailure(False, 1, 0, 0)
    clock.now = 120
    assert await fail_poll(bot, upstream, NetworkError("offline")) == PollingFailure(True, 1, 0, 120)


@pytest.mark.asyncio
async def test_timeout_identity_and_task_cancellation_are_preserved(polling):
    bot, upstream, _ = polling
    timeout = TimedOut()
    failure = await fail_poll(bot, upstream, timeout)
    assert failure.transient
    cancellation = asyncio.CancelledError()
    upstream.side_effect = cancellation
    with pytest.raises(asyncio.CancelledError) as caught:
        await bot.get_updates()
    assert caught.value is cancellation
    assert polling_failure(cancellation) is None


@pytest.mark.asyncio
async def test_state_is_not_shared_between_bot_instances(polling):
    first, upstream, clock = polling
    second = PollingBot(token="123456:SECOND_FAKE")
    try:
        for timestamp in (0, 30, 60):
            clock.now = timestamp
            await fail_poll(first, upstream, NetworkError("offline"))
        assert await fail_poll(second, upstream, NetworkError("offline")) == PollingFailure(True, 1, 0, 60)
    finally:
        for request in second._request:
            await request.shutdown()


@pytest.mark.asyncio
async def test_real_request_path_and_application_error_dispatch_are_offline():
    """Exercise PTB parsing/transport + process_error, not a second polling process."""
    calls = []
    fail = True

    def handle(request):
        method = request.url.path.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "getMe":
            result = {"id": 123456, "is_bot": True, "first_name": "Offline"}
        elif method == "getUpdates":
            if fail:
                raise httpx.ConnectError("synthetic TLS error", request=request)
            result = []
        elif method == "sendMessage":
            raise httpx.ConnectError("synthetic send error", request=request)
        else:
            raise AssertionError("Unexpected Telegram method")
        return httpx.Response(200, json={"ok": True, "result": result})

    def request(pool_size):
        return HTTPXRequest(connection_pool_size=pool_size, httpx_kwargs={
            "transport": httpx.MockTransport(handle), "trust_env": False,
        })

    bot = PollingBot(token="123456:UNIT_TEST_TOKEN", request=request(256), get_updates_request=request(1))
    application = Application.builder().bot(bot).build()
    captured = []

    async def on_error(update, context):
        captured.append((update, polling_failure(context.error)))

    application.add_error_handler(on_error)
    async with application:
        with pytest.raises(NetworkError) as caught:
            await bot.get_updates(timeout=10)
        await application.process_error(update=None, error=caught.value)
        tag = captured[0][1]
        assert captured == [(None, PollingFailure(True, 1, 0, tag.started_at))]
        assert tag.started_at is not None
        fail = False
        assert await bot.get_updates() == ()
        # Writes use the normal request; failures must never gain polling tags.
        with pytest.raises(NetworkError) as caught:
            await bot.send_message(777, "synthetic test")
        assert polling_failure(caught.value) is None
    assert calls == ["getMe", "getUpdates", "getUpdates", "sendMessage"]


@pytest.mark.asyncio
async def test_ptb_keeps_timeout_fast_retry_and_network_error_callback(polling, mocker):
    from telegram.ext._utils import networkloop

    bot, upstream, _ = polling
    error = NetworkError("offline")
    upstream.side_effect = [TimedOut(), error, ()]
    sleep = mocker.patch.object(networkloop, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    received = []

    async def action():
        await bot.get_updates()
        return False

    await networkloop.network_retry_loop(
        action_cb=action, on_err_cb=received.append, description="offline test",
        interval=0, max_retries=-1,
    )
    assert received == [error]
    assert polling_failure(error) == PollingFailure(True, 2, 0, 0)
    sleep.sleep.assert_awaited_once_with(1)
    assert bot._polling_failure_count == 0
