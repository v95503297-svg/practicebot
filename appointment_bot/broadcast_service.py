"""Жизненный цикл и фоновая оркестрация массовых рассылок."""

import asyncio
import logging
import time
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from .broadcast_audience import authorize, normalize_recipient_ids, select_recipients
from .broadcast_delivery import BroadcastDelivery
from .broadcast_models import (
    BROADCAST_RUNNING,
    RECIPIENT_FAILED,
    RECIPIENT_PENDING,
    BroadcastJob,
    BroadcastNotFoundError,
    BroadcastProgress,
    format_broadcast_progress,
)
from .broadcast_repository import BroadcastRepository
from .database import Database
from .database_models import BlockedUser, Broadcast, BroadcastRecipient, Client
from .repositories import ClientRepository, DatabaseOperationError


logger = logging.getLogger(__name__)
RECOVERY_BATCH_SIZE = 5
RECOVERY_BACKOFF_BASE = 30
RECOVERY_BACKOFF_MAX = 900


class BroadcastService:
    def __init__(
            self,
            db: Database,
            delay_seconds: float = 0.05,
            max_attempts: int = 3,
            delivery: BroadcastDelivery | None = None,
            clock=time.monotonic,
    ):
        self.db = db
        self.delay_seconds = delay_seconds
        self.max_attempts = max_attempts
        self.delivery = delivery or BroadcastDelivery(max_attempts=max_attempts)
        self._run_lock = asyncio.Lock()
        self._clock = clock
        self._scheduled = set()
        self._retry_state = {}
        self._recovery_cursor = 0
        self._recovery_task = None
        # At most one in-flight receipt, never a second copy of message bodies.
        self._pending_receipt = None

    @property
    def is_running(self) -> bool:
        """Включает доставку уже отменённой рассылки, ещё находящуюся в полёте."""
        return self._run_lock.locked() or (self._recovery_task is not None and not self._recovery_task.done())

    def create(self, admin_chat_id: int, message_text: str, *, recipient_ids=None) -> BroadcastProgress:
        selected = None
        if recipient_ids is not None:
            authorize(admin_chat_id)
            selected = normalize_recipient_ids(recipient_ids)
        session = self.db.get_session()
        try:
            chat_ids = (ClientRepository(session).get_all_chat_ids() if selected is None else
                        [recipient.chat_id for recipient in select_recipients(session, selected)])
            return BroadcastRepository(session).create(
                admin_chat_id,
                message_text,
                chat_ids,
            )
        finally:
            session.close()

    def get_progress(self, broadcast_id: int | None = None) -> BroadcastProgress | None:
        session = self.db.get_session()
        try:
            repository = BroadcastRepository(session)
            if broadcast_id is None:
                return repository.get_latest_progress()
            return repository.get_progress(broadcast_id)
        except BroadcastNotFoundError:
            return None
        finally:
            session.close()

    def cancel(self, broadcast_id: int) -> BroadcastProgress | None:
        session = self.db.get_session()
        try:
            return BroadcastRepository(session).cancel(broadcast_id)
        finally:
            session.close()

    def resume_pending(self, application) -> int:
        session = self.db.get_session()
        try:
            broadcast_ids = BroadcastRepository(session).get_resumable_ids()
        finally:
            session.close()
        for broadcast_id in broadcast_ids:
            application.create_task(
                self.run(broadcast_id, application.bot),
                name=f"broadcast-{broadcast_id}",
            )
        return len(broadcast_ids)

    def _retry_due(self, broadcast_id):
        return self._clock() >= self._retry_state.get(broadcast_id, (0, 0))[1]

    def _defer(self, broadcast_id, error):
        count = min(self._retry_state.get(broadcast_id, (0, 0))[0] + 1, 6)
        if len(self._retry_state) >= 100 and broadcast_id not in self._retry_state:
            self._retry_state.pop(next(iter(self._retry_state)))
        self._retry_state[broadcast_id] = (
            count, self._clock() + min(RECOVERY_BACKOFF_BASE * 2 ** (count - 1), RECOVERY_BACKOFF_MAX),
        )
        logger.warning("broadcast_deferred id=%s error_type=%s", broadcast_id, type(error).__name__)

    def _flush_receipt(self):
        if self._pending_receipt is None:
            return
        try:
            self._mark_recipient(*self._pending_receipt)
        except BroadcastNotFoundError:
            # Privacy/operator deletion is authoritative; never recreate rows.
            pass
        self._pending_receipt = None

    async def run(self, broadcast_id: int, bot: Any) -> bool:
        # A coroutine waiting for the shared lock is already scheduled.
        if broadcast_id in self._scheduled:
            return False
        self._scheduled.add(broadcast_id)
        try:
            async with self._run_lock:
                if not self._retry_due(broadcast_id):
                    return False
                if self._pending_receipt is not None and self._pending_receipt[0] != broadcast_id:
                    return False
                try:
                    self._flush_receipt()
                    await self._run_serialized(broadcast_id, bot)
                except Exception as error:
                    self._defer(broadcast_id, error)
                    return False
                self._retry_state.pop(broadcast_id, None)
                return True
        finally:
            self._scheduled.discard(broadcast_id)

    async def recover_pending(self, bot: Any) -> int:
        """One bounded periodic scan; no hot loops or replay of successful sends."""
        # A tracked recovery task is allowed to enter its own worker.
        if self._run_lock.locked():
            return 0
        count = 0
        if self._pending_receipt is not None:
            broadcast_id = self._pending_receipt[0]
            if not self._retry_due(broadcast_id):
                return 0
            count += int(await self.run(broadcast_id, bot))
            if self._pending_receipt is not None:
                return count
        try:
            with self.db.get_session() as session:
                repository = BroadcastRepository(session)
                ids = repository.get_resumable_ids(after_id=self._recovery_cursor, limit=RECOVERY_BATCH_SIZE)
                if not ids and self._recovery_cursor:
                    ids = repository.get_resumable_ids(limit=RECOVERY_BATCH_SIZE)
            self._recovery_cursor = ids[-1] if ids else 0
        except Exception as error:
            logger.warning("broadcast_recovery_scan_failed error_type=%s", type(error).__name__)
            return count
        for broadcast_id in ids:
            if broadcast_id not in self._scheduled and self._retry_due(broadcast_id):
                count += int(await self.run(broadcast_id, bot))
        return count

    def start_recovery(self, application, *, worker=None) -> bool:
        """Dispatch one tracked worker without keeping the periodic job waiting.

        Scheduler freshness measures this dispatcher, not delivery progress.
        A long audience or Telegram RetryAfter must not look like a dead timer.
        ``worker`` may wrap recovery in the scheduler's client-operation guard.
        """
        if self.is_running or self._scheduled:
            return False

        async def execute():
            return await (worker() if worker is not None else self.recover_pending(application.bot))

        coroutine = execute()
        try:
            task = application.create_task(coroutine, name="broadcast-recovery-worker")
        except Exception as error:
            coroutine.close()
            logger.warning("broadcast_recovery_dispatch_failed error_type=%s", type(error).__name__)
            return False
        self._recovery_task = task

        def completed(current):
            if self._recovery_task is current:
                self._recovery_task = None

        task.add_done_callback(completed)
        return True

    async def _run_serialized(self, broadcast_id: int, bot: Any) -> None:
        job = self._start(broadcast_id)
        if job is None:
            return

        for chat_id in self._pending_chat_ids(broadcast_id):
            if self._is_cancelled(broadcast_id):
                break
            status, attempts, last_error = await self._deliver(
                bot,
                chat_id,
                job.message_text,
                broadcast_id=broadcast_id,
            )
            self._pending_receipt = (
                broadcast_id,
                chat_id,
                status,
                attempts,
                last_error,
            )
            self._flush_receipt()
            if self.delay_seconds > 0:
                await asyncio.sleep(self.delay_seconds)

        progress = self._complete(broadcast_id)
        await self.delivery.send_report(
            bot,
            job.admin_chat_id,
            format_broadcast_progress(progress),
            broadcast_id,
        )

    async def _deliver(
            self,
            bot: Any,
            chat_id: int,
            message_text: str,
            *,
            broadcast_id: int | None = None,
    ) -> tuple[str, int, str | None]:
        def can_deliver():
            return self._recipient_available(chat_id, broadcast_id)

        if type(self.delivery) is BroadcastDelivery:
            return await self.delivery.deliver(bot, chat_id, message_text, can_deliver=can_deliver)
        # Preserve injected delivery implementations' three-argument contract.
        if not can_deliver():
            return RECIPIENT_FAILED, 0, "recipient_unavailable"
        return await self.delivery.deliver(bot, chat_id, message_text)

    def _recipient_available(self, chat_id: int, broadcast_id: int | None) -> bool:
        if type(chat_id) is not int or not 0 < chat_id < 2**63:
            return False
        try:
            with self.db.get_session() as session:
                query = session.query(Client.chat_id).filter(
                    Client.chat_id == chat_id,
                    ~Client.chat_id.in_(session.query(BlockedUser.chat_id)),
                )
                if broadcast_id is not None:
                    # A newly registered profile must not inherit a deleted
                    # recipient from an old in-memory audience snapshot.
                    query = query.filter(session.query(BroadcastRecipient.chat_id).join(
                        Broadcast, Broadcast.id == BroadcastRecipient.broadcast_id,
                    ).filter(
                        BroadcastRecipient.broadcast_id == broadcast_id,
                        BroadcastRecipient.chat_id == chat_id,
                        BroadcastRecipient.status == RECIPIENT_PENDING,
                        Broadcast.status == BROADCAST_RUNNING,
                    ).exists())
                return query.first() is not None
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось проверить возможность доставки рассылки.") from None

    def _start(self, broadcast_id: int) -> BroadcastJob | None:
        session = self.db.get_session()
        try:
            return BroadcastRepository(session).start(broadcast_id)
        finally:
            session.close()

    def _pending_chat_ids(self, broadcast_id: int) -> list[int]:
        session = self.db.get_session()
        try:
            return BroadcastRepository(session).get_pending_chat_ids(broadcast_id)
        finally:
            session.close()

    def _is_cancelled(self, broadcast_id: int) -> bool:
        session = self.db.get_session()
        try:
            return BroadcastRepository(session).is_cancelled(broadcast_id)
        finally:
            session.close()

    def _mark_recipient(
            self,
            broadcast_id: int,
            chat_id: int,
            status: str,
            attempts: int,
            last_error: str | None,
    ) -> bool:
        session = self.db.get_session()
        try:
            return BroadcastRepository(session).mark_recipient(
                broadcast_id,
                chat_id,
                status,
                attempts,
                last_error,
            )
        finally:
            session.close()

    def _complete(self, broadcast_id: int) -> BroadcastProgress:
        session = self.db.get_session()
        try:
            return BroadcastRepository(session).complete(broadcast_id)
        finally:
            session.close()
