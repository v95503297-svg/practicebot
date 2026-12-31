import datetime
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from appointment_bot.config import settings
from appointment_bot.broadcast_models import (
    BROADCAST_RUNNING,
    BroadcastProgress,
)
from appointment_bot.handlers.admin_handlers import (
    admin_command_help,
    broadcast_status,
    confirm_and_send_broadcast,
    health_status,
)
from appointment_bot.health import HealthMonitor, HealthReport


def _make_update(user_id: int):
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        message=message,
        effective_user=SimpleNamespace(id=user_id),
    )
    return update, message


@pytest.mark.asyncio
async def test_admin_command_lists_healthcheck():
    update, message = _make_update(settings.ADMIN_IDS[0])

    await admin_command_help(update, SimpleNamespace())

    assert "/health" in message.reply_text.await_args.args[0]
    assert "/clients" in message.reply_text.await_args.args[0]
    assert "/broadcast_status" in message.reply_text.await_args.args[0]
    assert "/broadcast_cancel" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_health_command_runs_fresh_check():
    update, message = _make_update(settings.ADMIN_IDS[0])
    monitor = object.__new__(HealthMonitor)
    monitor.run_check = AsyncMock(return_value=HealthReport(
        checked_at=datetime.datetime.now(datetime.timezone.utc),
        components={"database": True, "calendar": True, "telegram": True},
    ))
    bot = SimpleNamespace()
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"health_monitor": monitor}),
        bot=bot,
    )

    await health_status(update, context)

    monitor.run_check.assert_awaited_once_with(
        bot,
        send_notifications=False,
        send_heartbeat=False,
    )
    assert "работает" in message.reply_text.await_args_list[-1].args[0]


@pytest.mark.asyncio
async def test_confirm_broadcast_persists_before_scheduling():
    progress = BroadcastProgress(
        id=7,
        status=BROADCAST_RUNNING,
        total_count=2,
        sent_count=0,
        failed_count=0,
        pending_count=2,
    )
    service = SimpleNamespace(
        create=Mock(return_value=progress),
        run=AsyncMock(),
    )
    scheduled_tasks = []

    def create_task(coroutine, **kwargs):
        task = asyncio.create_task(coroutine)
        scheduled_tasks.append(task)
        return task

    update, message = _make_update(settings.ADMIN_IDS[0])
    update.effective_chat = SimpleNamespace(id=settings.ADMIN_IDS[0])
    message.text = "да"
    context = SimpleNamespace(
        user_data={"broadcast_message": "Текст"},
        application=SimpleNamespace(create_task=create_task),
        bot=SimpleNamespace(),
    )

    await confirm_and_send_broadcast(
        update,
        context,
        broadcast_service=service,
    )
    await asyncio.gather(*scheduled_tasks)

    service.create.assert_called_once_with(settings.ADMIN_IDS[0], "Текст")
    service.run.assert_awaited_once_with(7, context.bot)
    assert "#7" in message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_broadcast_status_shows_latest_progress():
    progress = BroadcastProgress(
        id=8,
        status=BROADCAST_RUNNING,
        total_count=10,
        sent_count=4,
        failed_count=1,
        pending_count=5,
    )
    service = SimpleNamespace(get_progress=Mock(return_value=progress))
    update, message = _make_update(settings.ADMIN_IDS[0])
    context = SimpleNamespace(args=[])

    await broadcast_status(update, context, broadcast_service=service)

    service.get_progress.assert_called_once_with(None)
    assert "Доставлено: 4" in message.reply_text.await_args.args[0]
