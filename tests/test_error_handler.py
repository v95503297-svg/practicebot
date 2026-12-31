from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update
from telegram.error import BadRequest, NetworkError

from appointment_bot.handlers import start_handlers
from appointment_bot.handlers.start_handlers import error_handler
from appointment_bot.telegram_polling import PollingFailure


@pytest.fixture
def incident(mocker):
    clock = SimpleNamespace(now=0.0)
    context = SimpleNamespace(error=ValueError("private details"), bot=SimpleNamespace(send_message=AsyncMock()),
                              application=SimpleNamespace(bot_data={}))
    mocker.patch.object(start_handlers.settings, "NOTIFY_USER_ID", 777)
    mocker.patch.object(start_handlers.settings, "MONITORING_NOTIFY_ADMIN", True)
    mocker.patch.object(start_handlers.settings, "ERROR_NOTIFICATION_COOLDOWN_SECONDS", 300)
    mocker.patch.object(start_handlers, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return context, clock


def poll_error(start, duration, *, transient=True, count=3):
    error = (NetworkError if transient else BadRequest)("private details")
    error._appointment_polling_failure = PollingFailure(transient, count, duration, start)
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize("source,text", [("internal", "внутренней работе"), ("action", "действия клиента"),
                                          ("job", "фоновой задаче")])
async def test_repeated_errors_need_full_five_minutes_then_send_once(incident, source, text):
    context, clock = incident
    update = None
    if source == "action":
        update = Mock(spec=Update)
        update.effective_message = SimpleNamespace(reply_text=AsyncMock())
    elif source == "job":
        context.job = SimpleNamespace(name="private details")
    for now in (0, 60, 120, 180, 240, 299.999, 300, 360, 420, 480, 540, 600, 660):
        clock.now = now
        await error_handler(update, context)
        assert context.bot.send_message.await_count == int(now >= 300)
        if source == "action":
            assert update.effective_message.reply_text.await_count >= 1
    recipient, message = context.bot.send_message.await_args.args
    assert recipient == 777 and text in message and "ValueError" in message and "private details" not in message


@pytest.mark.asyncio
async def test_unrelated_failures_and_quiet_intervals_do_not_add_up(incident):
    context, clock = incident
    for now in (0, 100, 200, 300, 900):
        clock.now = now
        await error_handler(None, context)
    # Separate exception classes, origins and background callbacks have separate clocks.
    for now in (900, 960, 1020, 1080, 1140, 1199):
        clock.now = now
        context.error = TypeError("private details")
        await error_handler(None, context)
    clock.now = 1200
    context.error = ValueError()
    await error_handler(None, context)
    context.error = TypeError()
    context.job = SimpleNamespace(callback=list.clear)
    await error_handler(None, context)
    context.job = SimpleNamespace(callback=dict.clear)
    await error_handler(None, context)
    await error_handler(Update(1), context)
    context.bot.send_message.assert_not_awaited()
    context.job = None
    await error_handler(None, context)
    context.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_successful_intervening_job_run_does_not_join_failures(incident):
    context, clock = incident
    context.job = SimpleNamespace(callback=list.clear, trigger=SimpleNamespace(interval=timedelta(minutes=5)))
    for now in (0, 600, 900):
        clock.now = now
        await error_handler(None, context)
        assert context.bot.send_message.await_count == int(now == 900)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["action", "job"])
async def test_real_route_success_resets_only_that_callback(incident, mocker, source):
    from telegram.ext import ConversationHandler
    from appointment_bot.admin_alerts import observed_job
    from appointment_bot.main import _mixed_update_conversation_handler

    context, clock = incident

    async def perform(*args):
        if clock.now != 250:
            raise ValueError("private details")

    if source == "job":
        context.job = SimpleNamespace(callback=observed_job(perform))
        update = None
        async def dispatch():
            return await context.job.callback(context)
    else:
        update = Update(1)
        router = _mixed_update_conversation_handler(entry_points=[], states={}, fallbacks=[])
        mocker.patch.object(ConversationHandler, "handle_update", side_effect=perform)
        async def dispatch():
            return await router.handle_update(update, context.application, (None, (), SimpleNamespace(callback=perform), None), context)

    for now in (0, 60, 120, 180, 240, 250, 300, 360, 420, 480, 540, 599.999, 600):
        clock.now = now
        try:
            await dispatch()
        except ValueError as error:
            context.error = error
            await error_handler(update, context)
        assert context.bot.send_message.await_count == int(now == 600)


@pytest.mark.asyncio
@pytest.mark.parametrize("transient", [True, False])
async def test_polling_requires_confirmed_duration_and_resets_on_new_episode(incident, caplog, transient):
    context, clock = incident
    for start, duration, total in ((0, 0, 0), (0, 299.999, 0), (0, 300, 1), (0, 601, 1),
                                    (602, 0, 1), (602, 299.999, 1), (602, 300, 2)):
        clock.now = start + duration
        context.error = poll_error(start, duration, transient=transient)
        context.error.__cause__ = ConnectionError("private connection URL")
        await error_handler(None, context)
        assert context.bot.send_message.await_count == total
    message = context.bot.send_message.await_args.args[1]
    assert "при получении сообщений" in message and "private" not in message
    if transient:
        assert "автоматически повторяет подключение" in message
        assert "ConnectionError" in caplog.text and "private" not in caplog.text
        assert all(record.levelname == "WARNING" for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["action", "job"])
async def test_update_or_job_does_not_inherit_duration_from_polling(incident, origin):
    context, _ = incident
    context.error = poll_error(0, 600)
    update = Update(1) if origin == "action" else None
    context.job = object() if origin == "job" else None
    await error_handler(update, context)
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,recipient", [(False, 777), (True, 0)])
async def test_disabled_notification_preferences_keep_persistent_polling_silent(incident, mocker, enabled, recipient):
    context, _ = incident
    mocker.patch.object(start_handlers.settings, "MONITORING_NOTIFY_ADMIN", enabled)
    mocker.patch.object(start_handlers.settings, "NOTIFY_USER_ID", recipient)
    context.error = poll_error(0, 300)
    await error_handler(None, context)
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_or_concurrent_delivery_retries_only_after_backoff(incident, caplog):
    context, clock = incident
    context.error = poll_error(0, 300)
    clock.now = 300

    async def unavailable(*args):
        await error_handler(None, context)
        raise NetworkError("private delivery token")

    context.bot.send_message.side_effect = unavailable
    await error_handler(None, context)
    clock.now = 329.999
    await error_handler(None, context)
    context.bot.send_message.assert_awaited_once()
    context.bot.send_message.side_effect = None
    clock.now = 330
    await error_handler(None, context)
    clock.now = 700
    await error_handler(None, context)
    assert context.bot.send_message.await_count == 2 and "private delivery token" not in caplog.text
