from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import traceback

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from telegram.error import Forbidden, NetworkError, RetryAfter

from appointment_bot.broadcasts import (
    BROADCAST_CANCELLED,
    BROADCAST_COMPLETED,
    BroadcastService,
)
from appointment_bot.database import (
    BroadcastRecipient,
    Client,
    ClientRepository,
    Database,
)
from appointment_bot.broadcast_models import BROADCAST_PENDING, BroadcastProgress
from appointment_bot.broadcast_repository import BroadcastRepository
from appointment_bot.database_models import Broadcast
from appointment_bot.repositories import DatabaseOperationError


def make_database(tmp_path) -> Database:
    database_path = tmp_path / "broadcasts.sqlite3"
    db = Database(f"sqlite:///{database_path.as_posix()}")
    db.migrate()
    return db


def add_clients(db: Database, *chat_ids: int) -> None:
    session = db.get_session()
    try:
        repository = ClientRepository(session)
        for chat_id in chat_ids:
            repository.save(Client(chat_id=chat_id, name=f"Клиент {chat_id}"))
    finally:
        session.close()


@pytest.mark.parametrize("chat_ids", [[202, 101, 202, "101"], []])
def test_create_returns_initial_progress_without_reading_after_commit(tmp_path, mocker, chat_ids):
    db = make_database(tmp_path)
    session = db.get_session()
    committed = False

    def after_commit(_session):
        nonlocal committed
        committed = True

    def reject_reads_after_commit(_connection, _cursor, statement, *_args):
        if committed:
            raise AssertionError("create must not query or refresh after commit")

    repository = BroadcastRepository(session)
    progress_read = mocker.patch.object(
        repository, "get_progress", side_effect=AssertionError("unexpected progress read")
    )
    event.listen(session, "after_commit", after_commit)
    event.listen(db.engine, "before_cursor_execute", reject_reads_after_commit)
    try:
        # A single-use iterable also verifies that recipient counting uses the
        # same normalized, deduplicated audience that is persisted.
        progress = repository.create(999, "Synthetic message", iter(chat_ids))
        assert committed
        progress_read.assert_not_called()
    finally:
        event.remove(db.engine, "before_cursor_execute", reject_reads_after_commit)
        event.remove(session, "after_commit", after_commit)
        session.close()

    expected_ids = sorted({int(chat_id) for chat_id in chat_ids})
    assert progress == BroadcastProgress(
        id=progress.id,
        status=BROADCAST_PENDING if expected_ids else BROADCAST_COMPLETED,
        total_count=len(expected_ids),
        sent_count=0,
        failed_count=0,
        pending_count=len(expected_ids),
    )
    with db.get_session() as check:
        stored = check.get(Broadcast, progress.id)
        assert stored is not None
        assert stored.status == progress.status
        assert (stored.completed_at is None) == bool(expected_ids)
        assert BroadcastRepository(check).get_pending_chat_ids(progress.id) == expected_ids


def test_create_commit_failure_rolls_back_without_exposing_sql(tmp_path, mocker):
    db = make_database(tmp_path)
    with db.get_session() as session:
        repository = BroadcastRepository(session)
        mocker.patch.object(
            session, "commit",
            side_effect=OperationalError(
                "INSERT synthetic-private-sql", {"message": "synthetic-private-message"},
                RuntimeError("synthetic-private-driver-error"),
            ),
        )
        rollback = mocker.spy(session, "rollback")
        progress_read = mocker.spy(repository, "get_progress")
        with pytest.raises(DatabaseOperationError) as caught:
            repository.create(999, "Synthetic message", [101])
        rollback.assert_called_once_with()
        progress_read.assert_not_called()
        assert caught.value.__cause__ is None
        rendered = "".join(traceback.format_exception(caught.value))
        assert "synthetic-private" not in rendered
        assert session.query(Broadcast).count() == 0
        assert session.query(BroadcastRecipient).count() == 0


@pytest.mark.asyncio
async def test_broadcast_persists_progress_and_failures(tmp_path):
    db = make_database(tmp_path)
    add_clients(db, 101, 202)
    service = BroadcastService(db, delay_seconds=0, max_attempts=2)
    progress = service.create(admin_chat_id=999, message_text="Сообщение")

    async def send_message(*, chat_id, text):
        if chat_id == 202:
            raise Forbidden("bot was blocked")

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))
    await service.run(progress.id, bot)

    result = service.get_progress(progress.id)
    assert result is not None
    assert result.status == BROADCAST_COMPLETED
    assert result.sent_count == 1
    assert result.failed_count == 1
    assert result.pending_count == 0

    session = db.get_session()
    try:
        failed = session.get(BroadcastRecipient, (progress.id, 202))
        assert failed.attempts == 1
        assert failed.last_error == "Forbidden"
    finally:
        session.close()


@pytest.mark.asyncio
async def test_broadcast_retries_after_telegram_rate_limit(mocker, tmp_path):
    db = make_database(tmp_path)
    add_clients(db, 101)
    service = BroadcastService(db, delay_seconds=0, max_attempts=3)
    progress = service.create(admin_chat_id=999, message_text="Сообщение")
    recipient_attempts = 0

    async def send_message(*, chat_id, text):
        nonlocal recipient_attempts
        if chat_id == 101:
            recipient_attempts += 1
            if recipient_attempts == 1:
                raise RetryAfter(1)

    sleep = mocker.patch(
        "appointment_bot.broadcast_delivery.asyncio.sleep",
        new_callable=AsyncMock,
    )
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))

    await service.run(progress.id, bot)

    result = service.get_progress(progress.id)
    assert result is not None
    assert result.sent_count == 1
    assert recipient_attempts == 2
    sleep.assert_awaited_once_with(1.1)


@pytest.mark.asyncio
async def test_broadcast_retries_after_network_error(mocker, tmp_path):
    db = make_database(tmp_path)
    add_clients(db, 101)
    service = BroadcastService(db, delay_seconds=0, max_attempts=3)
    progress = service.create(admin_chat_id=999, message_text="Сообщение")
    recipient_attempts = 0

    async def send_message(*, chat_id, text):
        nonlocal recipient_attempts
        if chat_id == 101:
            recipient_attempts += 1
            if recipient_attempts == 1:
                raise NetworkError("connection lost")

    sleep = mocker.patch(
        "appointment_bot.broadcast_delivery.asyncio.sleep",
        new_callable=AsyncMock,
    )
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))

    await service.run(progress.id, bot)

    result = service.get_progress(progress.id)
    assert result is not None
    assert result.sent_count == 1
    assert recipient_attempts == 2
    sleep.assert_awaited_once_with(1)


@pytest.mark.asyncio
async def test_unfinished_broadcast_resumes_after_restart(tmp_path):
    db = make_database(tmp_path)
    add_clients(db, 101)
    first_service = BroadcastService(db, delay_seconds=0)
    progress = first_service.create(admin_chat_id=999, message_text="Сообщение")

    resumed_coroutines = []

    def create_task(coroutine, **kwargs):
        resumed_coroutines.append(coroutine)

    bot = SimpleNamespace(send_message=AsyncMock())
    application = SimpleNamespace(bot=bot, create_task=Mock(side_effect=create_task))
    restarted_service = BroadcastService(db, delay_seconds=0)

    assert restarted_service.resume_pending(application) == 1
    assert len(resumed_coroutines) == 1
    await resumed_coroutines[0]

    result = restarted_service.get_progress(progress.id)
    assert result is not None
    assert result.status == BROADCAST_COMPLETED
    assert result.sent_count == 1


@pytest.mark.asyncio
async def test_cancelled_broadcast_does_not_send_pending_messages(tmp_path):
    db = make_database(tmp_path)
    add_clients(db, 101, 202)
    service = BroadcastService(db, delay_seconds=0)
    progress = service.create(admin_chat_id=999, message_text="Сообщение")

    cancelled = service.cancel(progress.id)
    assert cancelled is not None
    assert cancelled.status == BROADCAST_CANCELLED

    bot = SimpleNamespace(send_message=AsyncMock())
    await service.run(progress.id, bot)

    bot.send_message.assert_not_awaited()
