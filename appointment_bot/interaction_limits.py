"""Temporary per-user flood protection, independent of persistent client blocks.

Only incoming messages/buttons are stopped. No DB, scheduler or user-data writes:
bookings, reminders and drafts survive. Counters intentionally expire on restart.
"""

import asyncio
import logging
import math
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime

from telegram import Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, TypeHandler

from .config import settings
from .runtime_metrics import observe

logger = logging.getLogger(__name__)
BURST_SECONDS, BURST_LIMIT = 10, 20
WINDOW_SECONDS, WINDOW_LIMIT = 60, 60
SHORT_PAUSE, LONG_PAUSE = 30, 300
HISTORY_SECONDS = 1800
MAX_USERS = 4096
REPLY_INTERVAL, ADMIN_NOTICE_INTERVAL = 30, 60
MAX_PENDING_PER_USER, MAX_PENDING_ACTIONS, MAX_PENDING_NOTICES = 3, 256, 64


@dataclass
class _UserWindow:
    seen_at: float
    actions: deque = field(default_factory=lambda: deque(maxlen=WINDOW_LIMIT))
    rejected: deque = field(default_factory=lambda: deque(maxlen=BURST_LIMIT - 1))
    blocked_until: float = 0
    long_pause: bool = False
    violation_at: float = -math.inf
    reply_at: float = -math.inf
    busy_reply_at: float = -math.inf
    admin_notice_at: float = -math.inf


@dataclass(frozen=True)
class Limited:
    retry_after: int
    notify_user: bool
    notify_admin: bool = False


@dataclass(frozen=True)
class Busy:
    """Capacity refusal without a user violation or a timed pause."""

    notify_user: bool
    notify_admin: bool = False


def _exceeds_window(previous, action_at, limit, seconds):
    # Message send times may precede an already received callback. Never assume
    # FIFO receipt order is chronological, or merge two adjacent time windows.
    if len(previous) < limit:
        return False
    ordered = sorted((*previous, action_at))
    return any(ordered[index + limit] - start < seconds
               for index, start in enumerate(ordered[:-limit]))


def _remember_newest(previous, action_at):
    # A large delayed batch must not evict evidence of current callbacks/flood.
    # Check the candidate before retaining the newest *logical* timestamps.
    ordered = sorted((*previous, action_at))
    previous.clear()
    previous.extend(ordered[-previous.maxlen:])


class InteractionLimiter:
    """Synchronous decisions before any await; bounded memory and reply volume."""

    def __init__(self, *, clock=time.monotonic, wall_clock=time.time, max_users=MAX_USERS):
        self.clock, self.max_users = clock, max_users
        # One stable mapping: later wall-clock adjustments cannot move earlier
        # actions or alter monotonic pause/expiry deadlines.
        self.wall_origin = wall_clock() - clock()
        self.users = OrderedDict()
        self.admin_notice_at = self.capacity_notice_at = -math.inf

    def _action_time(self, message_date, now):
        if isinstance(message_date, datetime) and message_date.tzinfo is not None:
            try:
                if message_date.utcoffset() is not None:
                    timestamp = message_date.timestamp()
                    if math.isfinite(timestamp):
                        return min(now, timestamp - self.wall_origin)
            except (OverflowError, OSError, TypeError, ValueError):
                pass
        return now

    def check(self, user_id, *, message_date=None):
        now = self.clock()
        action_at = self._action_time(message_date, now)
        while self.users and next(iter(self.users.values())).seen_at <= now - HISTORY_SECONDS:
            self.users.popitem(last=False)
        state = self.users.get(user_id)
        if state is None:
            if len(self.users) >= self.max_users:
                # Never evict a currently restricted user to admit another id.
                return self.busy(user_id)
            state = self.users[user_id] = _UserWindow(now)
        state.seen_at = now
        self.users.move_to_end(user_id)
        new_long_pause = False
        if state.blocked_until > now:
            if not state.long_pause:
                if _exceeds_window(state.rejected, action_at, BURST_LIMIT - 1, BURST_SECONDS):
                    self._pause(state, now, LONG_PAUSE)
                    new_long_pause = True
                else:
                    _remember_newest(state.rejected, action_at)
            # Clicking during a long pause does not extend it indefinitely.
        else:
            if (not _exceeds_window(state.actions, action_at, WINDOW_LIMIT, WINDOW_SECONDS)
                    and not _exceeds_window(state.actions, action_at, BURST_LIMIT, BURST_SECONDS)):
                _remember_newest(state.actions, action_at)
                return None
            duration = LONG_PAUSE if now - state.violation_at < HISTORY_SECONDS else SHORT_PAUSE
            self._pause(state, now, duration)
            new_long_pause = duration == LONG_PAUSE
        notify_user = new_long_pause or now - state.reply_at >= REPLY_INTERVAL
        if notify_user:
            state.reply_at = now
        notify_admin = (new_long_pause and now - state.admin_notice_at >= HISTORY_SECONDS
                        and now - self.admin_notice_at >= ADMIN_NOTICE_INTERVAL)
        if notify_admin:
            state.admin_notice_at = self.admin_notice_at = now
        return Limited(max(1, math.ceil(state.blocked_until - now)), notify_user, notify_admin)

    def busy(self, user_id):
        """Coalesce capacity notices independently of abuse history and warnings."""
        now = self.clock()
        state = self.users.get(user_id)
        replied_at = state.busy_reply_at if state is not None else self.capacity_notice_at
        notify = now - replied_at >= REPLY_INTERVAL
        if notify:
            if state is not None:
                state.busy_reply_at = now
            else:
                self.capacity_notice_at = now
        return Busy(notify)

    @staticmethod
    def _pause(state, now, duration):
        state.actions.clear()
        state.rejected.clear()
        state.blocked_until = now + duration
        state.long_pause = duration == LONG_PAUSE
        state.violation_at = now


def _client_id(update):
    user = update.effective_user
    if (user is not None and user.id not in settings.ADMIN_IDS
            and (update.message or update.callback_query)):
        return user.id
    return None


@dataclass
class _QueuedInteraction:
    update: Update
    decision: Limited | Busy | None = None
    expires_at: float = 0
    queued_at: float = 0


class InteractionUpdateQueue(asyncio.Queue):
    """Admission control for PTB's *sequential* update consumer.

    put/put_nowait decide synchronously, before Calendar/DB handlers can run.
    Only accepted work and bounded, coalesced notices enter the actual FIFO.
    Controls (including PTB's stop sentinel) retain standard Queue semantics.
    """

    def __init__(self, limiter=None, *, max_per_user=MAX_PENDING_PER_USER,
                 max_pending=MAX_PENDING_ACTIONS, max_notices=MAX_PENDING_NOTICES):
        super().__init__()
        self.limiter = limiter if limiter is not None else InteractionLimiter()
        self.max_per_user, self.max_pending, self.max_notices = max_per_user, max_pending, max_notices
        self.pending = {}
        self.pending_count = 0
        self.notices = {}
        self._admitted = None

    def put_nowait(self, item):
        if not isinstance(item, Update):
            return super().put_nowait(item)
        # Edited messages are ignored by the router too; do not let them build a backlog.
        if item.edited_message or item.edited_channel_post or item.edited_business_message:
            return
        if item.message or item.callback_query:
            user, chat = item.effective_user, item.effective_chat
            if not (user and chat and chat.type == "private"
                    and chat.id == user.id and user.id > 0):
                # Unsupported chats must not occupy the FIFO, trigger replies or
                # spend the sender's private-chat allowance. The router repeats
                # this check for direct process_update calls.
                return
        user_id = _client_id(item)
        if user_id is None:
            return super().put_nowait(item)
        # Telegram can batch messages after a network outage. Use their actual
        # send dates, but never callback.message.date (the old keyboard's date,
        # not the click's). Every attempt counts even if the queue is full.
        decision = self.limiter.check(user_id, message_date=getattr(item.message, "date", None))
        if (decision is None and (self.pending.get(user_id, 0) >= self.max_per_user
                                  or self.pending_count >= self.max_pending)):
            decision = self.limiter.busy(user_id)
        if decision is None:
            self.pending[user_id] = self.pending.get(user_id, 0) + 1
            self.pending_count += 1
            return super().put_nowait(_QueuedInteraction(item, queued_at=self.limiter.clock()))
        existing = self.notices.get(user_id)
        expires_at = (self.limiter.clock() + decision.retry_after
                      if isinstance(decision, Limited) else 0)
        if existing is not None:
            # Capacity can become real flood while a notice waits; a pause can
            # also expire before the next capacity refusal. Keep the newest reason
            # and any warning/admin delivery already owed in the one notice slot.
            notify_user = existing.decision.notify_user or decision.notify_user
            notify_admin = existing.decision.notify_admin or decision.notify_admin
            existing.decision = (Limited(decision.retry_after, notify_user, notify_admin)
                                 if isinstance(decision, Limited) else Busy(notify_user, notify_admin))
            existing.expires_at = expires_at
            existing.update = item
        elif ((decision.notify_user or decision.notify_admin)
              and len(self.notices) < self.max_notices):
            notice = _QueuedInteraction(item, decision, expires_at, self.limiter.clock())
            self.notices[user_id] = notice
            super().put_nowait(notice)
        # Dropped updates never increment Queue's unfinished-task counter and never
        # become delayed booking/confirmation commands after the pause expires.

    def _get(self):
        item = super()._get()
        self._admitted = item if isinstance(item, _QueuedInteraction) else None
        if self._admitted is None:
            return item
        observe("queue_wait", self.limiter.clock() - item.queued_at)
        user_id = item.update.effective_user.id
        if item.decision is not None:
            self.notices.pop(user_id)
        else:
            self.pending_count -= 1
            self.pending[user_id] -= 1
            if not self.pending[user_id]:
                del self.pending[user_id]
        return item.update

    def take_admission(self, update):
        """Consume the one in-flight receipt; queued input must not be counted twice."""
        if self._admitted is not None and self._admitted.update is update:
            item, self._admitted = self._admitted, None
            return item
        return None


def build_interaction_limit_handler(limiter=None):
    limiter = limiter if limiter is not None else InteractionLimiter()

    async def guard(update, context):
        user_id = _client_id(update)
        if user_id is None:
            return
        queue = getattr(getattr(context, "application", None), "update_queue", None)
        queued_notice = False
        if isinstance(queue, InteractionUpdateQueue):
            item = queue.take_admission(update)
            if item is None:
                # Direct process_update calls (offline tests/custom input) still have a guard.
                decision = queue.limiter.check(user_id, message_date=getattr(update.message, "date", None))
            else:
                decision = item.decision
                queued_notice = decision is not None
                if isinstance(decision, Limited):
                    decision = Limited(max(0, math.ceil(item.expires_at - queue.limiter.clock())),
                                       decision.notify_user, decision.notify_admin)
        else:
            decision = limiter.check(user_id, message_date=getattr(update.message, "date", None))
        if decision is None:
            return
        if isinstance(decision, Busy):
            message = ("Бот сейчас обрабатывает предыдущие запросы. Это действие не выполнено. "
                       "Дождитесь ответа и повторите его при необходимости. Ваши записи и напоминания сохранены.")
        else:
            intro = (f"Слишком много действий подряд. Попробуйте через {decision.retry_after} сек.\n"
                     if decision.retry_after else "Лишние действия отклонены. Пауза закончилась, можно продолжить.\n")
            message = (intro +
                       "Ваши записи и напоминания сохранены. Если вопрос срочный, свяжитесь с терапевтом напрямую.")
        try:
            if decision.notify_user:
                try:
                    if update.callback_query:
                        try:
                            await update.callback_query.answer(message, show_alert=True)
                        except BadRequest as exc:
                            # A sequential handler can outlive Telegram's callback
                            # window. Fall back only for a definite expiry in a
                            # private chat, never after an ambiguous network error.
                            if (not queued_notice or "query is too old" not in str(exc).lower()
                                    or not update.effective_chat or update.effective_chat.type != "private"):
                                raise
                            await context.bot.send_message(chat_id=update.effective_chat.id,
                                                           text=message, parse_mode=None)
                    elif update.effective_chat and update.effective_chat.type == "private":
                        await update.message.reply_text(message, parse_mode=None)
                except TelegramError:
                    logger.warning("Interaction-limit notice unavailable; action remains rejected.")
            if decision.notify_admin and settings.ADMIN_IDS:
                recipient = (settings.NOTIFY_USER_ID if settings.NOTIFY_USER_ID in settings.ADMIN_IDS
                             else settings.ADMIN_IDS[0])
                try:
                    await context.bot.send_message(
                        chat_id=recipient,
                        text=(f"🛡 Защита от частых действий\n\nПользователь ID: {user_id}\n"
                              "Сработала временная пауза на 5 минут из-за повторного превышения лимита.\n"
                              "Записи и напоминания не менялись. Ограничение снимается автоматически.\n"
                              "Клиентская база: /clients"),
                        parse_mode=None, protect_content=True,
                    )
                except TelegramError:
                    logger.warning("Interaction-limit admin notice unavailable; action remains rejected.")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Interaction-limit delivery failed; action remains rejected.")
        # Delivery failure must never allow a rejected action to reach handlers;
        # task cancellation, unlike a delivery failure, must reach the caller.
        raise ApplicationHandlerStop

    return TypeHandler(Update, guard)
