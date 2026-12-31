"""Temporary input throttling: no real Telegram, Calendar or client mutations."""

import asyncio
import time
from copy import deepcopy
from datetime import datetime, timezone, tzinfo
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update
from telegram.error import BadRequest, TimedOut
from telegram.ext import Application, ApplicationHandlerStop, TypeHandler

from appointment_bot import interaction_limits as limits, main
from appointment_bot.config import settings
from test_menu_scenarios import OfflineTelegramRequest


@pytest.fixture
def clocked():
    now = [0.0]
    return SimpleNamespace(now=now, limiter=limits.InteractionLimiter(clock=lambda: now[0], wall_clock=lambda: 0))


def burst(limiter, user=202):
    for _ in range(limits.BURST_LIMIT):
        assert limiter.check(user) is None
    result = limiter.check(user)
    assert result.retry_after == limits.SHORT_PAUSE
    return result


def escalate(limiter, user=202):
    burst(limiter, user)
    for _ in range(limits.BURST_LIMIT):
        result = limiter.check(user)
    assert result.retry_after == limits.LONG_PAUSE
    return result


def test_burst_pause_recovers_and_other_client_remains_unaffected(clocked):
    c = clocked
    decision = burst(c.limiter)
    assert decision.notify_user and not decision.notify_admin
    assert c.limiter.check(202).notify_user is False
    assert c.limiter.check(303) is None
    c.now[0] = limits.SHORT_PAUSE
    assert c.limiter.check(202) is None


def test_queue_timing_does_not_change_admission_or_abuse_state(clocked, monkeypatch):
    observations = []
    monkeypatch.setattr(limits, "observe", lambda name, seconds: observations.append((name, seconds)))
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    update = incoming()
    queue.put_nowait(update)
    clocked.now[0] = 7
    assert queue.get_nowait() is update
    assert queue.take_admission(update).decision is None
    assert observations == [("queue_wait", 7)]
    assert clocked.limiter.users[202].blocked_until == 0
    assert queue.pending_count == 0
    queue.task_done()


def test_sustained_window_and_boundary(clocked):
    c = clocked
    for index in range(limits.WINDOW_LIMIT):
        c.now[0] = index * 0.9
        assert c.limiter.check(202) is None
    assert c.limiter.check(202).retry_after == limits.SHORT_PAUSE
    normal = limits.InteractionLimiter(clock=lambda: c.now[0])
    for index in range(300):
        c.now[0] = index * 1.01
        assert normal.check(303) is None


def test_continuing_flood_escalates_once_and_never_extends_long_pause(clocked):
    c = clocked
    result = escalate(c.limiter)
    assert result.notify_user and result.notify_admin
    for _ in range(1000):
        denied = c.limiter.check(202)
        assert not denied.notify_user and not denied.notify_admin
    assert len(c.limiter.users[202].rejected) == 0
    c.now[0] = limits.LONG_PAUSE - 1
    assert c.limiter.check(202).retry_after == 1
    c.now[0] = limits.LONG_PAUSE
    assert c.limiter.check(202) is None


def test_repeat_violation_after_short_pause_gets_five_minutes(clocked):
    c = clocked
    burst(c.limiter)
    c.now[0] = limits.SHORT_PAUSE
    for _ in range(limits.BURST_LIMIT):
        assert c.limiter.check(202) is None
    decision = c.limiter.check(202)
    assert decision.retry_after == limits.LONG_PAUSE and decision.notify_admin


def test_old_violation_expires_and_restart_does_not_create_persistent_block(clocked):
    c = clocked
    escalate(c.limiter)
    fresh = limits.InteractionLimiter(clock=lambda: c.now[0])
    assert fresh.check(202) is None
    c.now[0] = limits.HISTORY_SECONDS
    assert burst(c.limiter).retry_after == limits.SHORT_PAUSE


def test_per_user_and_global_admin_notice_limits(clocked):
    c = clocked
    assert escalate(c.limiter, 202).notify_admin
    assert not escalate(c.limiter, 303).notify_admin
    c.now[0] = limits.ADMIN_NOTICE_INTERVAL
    assert escalate(c.limiter, 404).notify_admin
    c.now[0] = limits.LONG_PAUSE
    for _ in range(limits.BURST_LIMIT):
        assert c.limiter.check(202) is None
    assert not c.limiter.check(202).notify_admin


def test_capacity_is_bounded_without_evicting_restricted_users_and_expires(clocked):
    c = clocked
    limiter = limits.InteractionLimiter(clock=lambda: c.now[0], max_users=2)
    burst(limiter, 202)
    assert limiter.check(303) is None
    capacity = limiter.check(404)
    assert isinstance(capacity, limits.Busy) and capacity.notify_user
    assert not capacity.notify_admin and 404 not in limiter.users
    for user in range(500, 1500):
        assert not limiter.check(user).notify_user
    assert len(limiter.users) == 2 and 202 in limiter.users
    assert limiter.check(202) is not None
    c.now[0] = limits.HISTORY_SECONDS
    assert limiter.check(404) is None
    assert list(limiter.users) == [404]


def scenario(*, callback=False, user=202):
    message = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(answer=AsyncMock()) if callback else None
    update = SimpleNamespace(effective_user=SimpleNamespace(id=user),
                             effective_chat=SimpleNamespace(type="private"),
                             message=None if callback else message, callback_query=query)
    context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()),
                              user_data={"booking_confirmation": {"token": "synthetic"}},
                              bot_data={"db": Mock(), "scheduler_service": Mock()})
    return update, context, query.answer if callback else message.reply_text


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True])
@pytest.mark.parametrize("delivery_fails", [False, True])
async def test_denied_actions_do_not_change_drafts_or_touch_services(clocked, callback, delivery_fails):
    update, context, send = scenario(callback=callback)
    for _ in range(limits.BURST_LIMIT):
        clocked.limiter.check(202)
    if delivery_fails:
        send.side_effect = TimedOut("Synthetic timeout")
    before = deepcopy(context.user_data)
    guard = limits.build_interaction_limit_handler(clocked.limiter)
    with pytest.raises(ApplicationHandlerStop):
        await guard.callback(update, context)
    assert context.user_data == before
    assert not context.bot_data["db"].mock_calls and not context.bot_data["scheduler_service"].mock_calls
    assert "30 сек." in send.await_args.args[0]
    assert len(send.await_args.args[0]) <= 200  # Telegram callback alerts have a small text budget.
    with pytest.raises(ApplicationHandlerStop):
        await guard.callback(update, context)
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_notice_failure_never_opens_access(clocked):
    update, context, send = scenario(callback=True)
    burst(clocked.limiter)
    for _ in range(limits.BURST_LIMIT - 1):
        clocked.limiter.check(202)
    send.side_effect = BadRequest("Synthetic expired callback")
    context.bot.send_message.side_effect = TimedOut("Synthetic timeout")
    with pytest.raises(ApplicationHandlerStop):
        await limits.build_interaction_limit_handler(clocked.limiter).callback(update, context)
    notice = context.bot.send_message.await_args.kwargs
    assert notice["chat_id"] in settings.ADMIN_IDS and notice["protect_content"]
    assert "202" in notice["text"]


@pytest.mark.asyncio
async def test_admins_and_non_interactive_updates_do_not_enter_limiter():
    limiter = Mock()
    guard = limits.build_interaction_limit_handler(limiter)
    update, context, _ = scenario(user=settings.ADMIN_IDS[0])
    await guard.callback(update, context)
    update.effective_user = None
    await guard.callback(update, context)
    update.effective_user = SimpleNamespace(id=202)
    update.message = update.callback_query = None
    await guard.callback(update, context)
    limiter.check.assert_not_called()


@pytest.mark.asyncio
async def test_production_guard_order_blocks_before_db_and_routes_other_users(clocked, monkeypatch, booking_scenario):
    monkeypatch.setattr(main, "build_interaction_limit_handler", lambda: limits.build_interaction_limit_handler(clocked.limiter))
    db = booking_scenario.db
    reads = Mock(wraps=db.get_session)
    monkeypatch.setattr(db, "get_session", reads)
    seen, errors = [], []
    app = (Application.builder().token("123:offline-test-token").request(OfflineTelegramRequest())
           .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
           .concurrent_updates(False).build())
    main.register_update_guards(app, db)
    async def reached(update, context):
        seen.append(update.effective_user.id)
    async def on_error(update, context):
        errors.append(type(context.error).__name__)
    app.add_handler(TypeHandler(Update, reached))
    app.add_error_handler(on_error)
    for _ in range(limits.BURST_LIMIT):
        clocked.limiter.check(202)
    def event(user, *, edited=False):
        return Update.de_json({"update_id": user, "edited_message" if edited else "message": {
            "message_id": 1, "date": 1, "chat": {"id": user, "type": "private"},
            "from": {"id": user, "is_bot": False, "first_name": "Synthetic"}, "text": "/start",
        }}, app.bot)
    async with app:
        await app.process_update(event(202))
        await app.process_update(event(303, edited=True))
        reads.assert_not_called()
        assert 303 not in clocked.limiter.users
        await app.process_update(event(303))
        await app.process_update(event(settings.ADMIN_IDS[0]))
    assert errors == [] and seen == [303, settings.ADMIN_IDS[0]]
    assert reads.called


def incoming(user=202, sequence=1, *, bot=None, callback=False, edited=None, date=None):
    person = {"id": user, "is_bot": False, "first_name": "Synthetic"}
    message = {"message_id": sequence, "date": int(time.time()) if date is None else date,
               "chat": {"id": user, "type": "private"},
               "from": person, "text": "/slow"}
    if callback:
        content = {"callback_query": {"id": f"synthetic-{sequence}", "from": person,
                                      "chat_instance": "offline", "data": "slow", "message": message}}
    else:
        content = {edited or "message": message}
    return Update.de_json({"update_id": sequence, **content}, bot)


def queued_application(clocked, db, **queue_options):
    queue = limits.InteractionUpdateQueue(clocked.limiter, **queue_options)
    request, errors = OfflineTelegramRequest(), []
    app = (Application.builder().token("123:offline-test-token").request(request)
           .get_updates_request(OfflineTelegramRequest()).updater(None).job_queue(None)
           .update_queue(queue).concurrent_updates(False).build())
    main.register_update_guards(app, db)

    async def on_error(_update, context):
        errors.append(type(context.error).__name__)

    app.add_error_handler(on_error)
    return SimpleNamespace(app=app, queue=queue, request=request, errors=errors)


@pytest.mark.parametrize("callback", [False, True])
@pytest.mark.parametrize("chat_type", ["group", "supergroup", "foreign_private"])
def test_unsupported_chat_flood_never_enters_queue_or_private_allowance(clocked, callback, chat_type):
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    for seq in range(100):
        data = incoming(sequence=seq, callback=callback).to_dict()
        message = data["callback_query"]["message"] if callback else data["message"]
        message["chat"].update(id=-100777 if chat_type != "foreign_private" else 303,
                               type="private" if chat_type == "foreign_private" else chat_type)
        queue.put_nowait(Update.de_json(data, None))
    assert queue.empty() and queue.pending_count == 0
    assert not queue.pending and not queue.notices and not clocked.limiter.users
    assert queue._unfinished_tasks == 0

    private = incoming(sequence=101)
    queue.put_nowait(private)
    assert queue.qsize() == queue.pending_count == 1
    assert queue.get_nowait() is private
    assert queue.take_admission(private).decision is None
    assert clocked.limiter.users[202].blocked_until == 0
    assert len(clocked.limiter.users[202].actions) == 1
    queue.task_done()


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True])
async def test_four_ordinary_clicks_while_busy_never_pause_or_escalate(
        clocked, booking_scenario, callback):
    c = queued_application(clocked, booking_scenario.db)
    handled = []

    async def reached(update, _context):
        handled.append(update.update_id)

    c.app.add_handler(TypeHandler(Update, reached))
    async with c.app:
        await c.app.start()
        for cycle in range(2):
            for seq in range(4):
                clocked.now[0] = cycle * 60 + seq * 5
                await c.queue.put(incoming(sequence=cycle * 10 + seq, bot=c.app.bot, callback=callback))
            state = clocked.limiter.users[202]
            assert state.blocked_until == 0 and state.violation_at == -float("inf")
            assert len(state.actions) == 4 * (cycle + 1) and not state.long_pause
            assert c.queue.pending_count == 3 and len(c.queue.notices) == 1
            assert isinstance(c.queue.notices[202].decision, limits.Busy)
            await asyncio.wait_for(c.queue.join(), 2)
        # A freed slot is immediately usable: there is no 30-second capacity ban.
        await c.queue.put(incoming(sequence=100, bot=c.app.bot))
        await asyncio.wait_for(c.queue.join(), 2)
        await c.app.stop()
    assert handled == [0, 1, 2, 10, 11, 12, 100]
    notices = [call["parameters"] for call in c.request.calls
               if call["method"] in {"sendMessage", "answerCallbackQuery"}]
    assert len(notices) == 2
    for notice in notices:
        assert "Бот сейчас обрабатывает" in notice["text"]
        assert "Это действие не выполнено" in notice["text"]
        assert "Слишком много" not in notice["text"] and "сек." not in notice["text"]
        assert len(notice["text"]) <= 200
    assert not c.errors and not c.request.unexpected


@pytest.mark.asyncio
async def test_global_queue_capacity_does_not_ban_a_new_client(clocked):
    queue = limits.InteractionUpdateQueue(clocked.limiter, max_pending=1)
    await queue.put(incoming(202))
    clocked.now[0] = 5
    await queue.put(incoming(303, sequence=2))
    assert isinstance(queue.notices[303].decision, limits.Busy)
    state = clocked.limiter.users[303]
    assert state.blocked_until == 0 and state.violation_at == -float("inf")
    assert list(state.actions) == [5]
    while not queue.empty():
        queue.take_admission(queue.get_nowait())
        queue.task_done()
    retry = incoming(303, sequence=3)
    await queue.put(retry)
    assert queue.get_nowait() is retry
    assert queue.take_admission(retry).decision is None
    queue.task_done()
    await asyncio.wait_for(queue.join(), 1)
    assert list(state.actions) == [5, 5]
    assert state.blocked_until == 0 and state.violation_at == -float("inf")


@pytest.mark.parametrize("global_capacity", [False, True])
@pytest.mark.parametrize("spacing,allowed", [(0, limits.BURST_LIMIT), (0.9, limits.WINDOW_LIMIT)])
def test_dropped_capacity_attempts_still_count_toward_real_flood(
        clocked, global_capacity, spacing, allowed):
    queue = limits.InteractionUpdateQueue(clocked.limiter, max_per_user=1,
                                          max_pending=1 if global_capacity else 256)
    if global_capacity:
        queue.put_nowait(incoming(303))
    for seq in range(allowed):
        clocked.now[0] = seq * spacing
        queue.put_nowait(incoming(sequence=seq, callback=bool(seq % 2)))
        state = clocked.limiter.users[202]
        assert state.blocked_until == 0 and state.violation_at == -float("inf")
    assert isinstance(queue.notices[202].decision, limits.Busy)
    assert len(state.actions) == allowed
    queue.put_nowait(incoming(sequence=allowed))
    assert isinstance(queue.notices[202].decision, limits.Limited)
    assert queue.notices[202].decision.retry_after == limits.SHORT_PAUSE
    assert queue.notices[202].decision.notify_user and not queue.notices[202].decision.notify_admin
    assert state.blocked_until == clocked.now[0] + limits.SHORT_PAUSE
    for seq in range(limits.BURST_LIMIT):
        queue.put_nowait(incoming(sequence=allowed + seq + 1))
    assert queue.notices[202].decision.retry_after == limits.LONG_PAUSE
    assert queue.notices[202].decision.notify_admin
    assert queue.pending_count == 1 and len(queue.notices) == 1 and queue.qsize() == 2


def test_expired_flood_notice_merges_into_current_busy_notice_without_new_violation(clocked):
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    for seq in range(100):
        queue.put_nowait(incoming(sequence=seq))
    violation = clocked.limiter.users[202].violation_at
    clocked.now[0] = limits.LONG_PAUSE + 1
    queue.put_nowait(incoming(sequence=101))
    notice = queue.notices[202]
    assert isinstance(notice.decision, limits.Busy)
    assert notice.decision.notify_user and notice.decision.notify_admin
    assert notice.update.update_id == 101
    assert clocked.limiter.users[202].violation_at == violation
    assert clocked.limiter.users[202].blocked_until == limits.LONG_PAUSE
    assert queue.pending_count == 3 and queue.qsize() == 4


@pytest.mark.asyncio
async def test_delivered_busy_notice_does_not_suppress_real_flood_warning(clocked):
    queue = limits.InteractionUpdateQueue(clocked.limiter, max_pending=0)
    queue.put_nowait(incoming())
    first = queue.get_nowait()
    assert isinstance(queue.take_admission(first).decision, limits.Busy)
    queue.task_done()
    for seq in range(1, limits.BURST_LIMIT):
        queue.put_nowait(incoming(sequence=seq))
    assert queue.empty()  # Capacity notices share one 30-second budget per user.
    queue.put_nowait(incoming(sequence=limits.BURST_LIMIT))
    assert queue.notices[202].decision == limits.Limited(limits.SHORT_PAUSE, True)
    notice = queue.get_nowait()
    queue.take_admission(notice)
    queue.task_done()
    await asyncio.wait_for(queue.join(), 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["expired", "timeout", "other_bad_request"])
@pytest.mark.parametrize("chat_type", ["private", "group"])
async def test_queued_busy_callback_fallback_only_for_definite_private_expiry(
        clocked, booking_scenario, monkeypatch, failure, chat_type):
    c = queued_application(clocked, booking_scenario.db)
    reads = Mock(wraps=booking_scenario.db.get_session)
    monkeypatch.setattr(booking_scenario.db, "get_session", reads)
    handled = AsyncMock()
    c.app.add_handler(TypeHandler(Update, handled))
    error = {"expired": BadRequest("Query is too old and response timeout expired or query id is invalid"),
             "timeout": TimedOut("Synthetic"), "other_bad_request": BadRequest("Synthetic invalid request")}[failure]
    answer = AsyncMock(side_effect=error)
    monkeypatch.setattr(type(c.app.bot), "answer_callback_query", answer)
    async with c.app:
        for seq in range(4):
            clocked.now[0] = seq * 5
            update = incoming(sequence=seq, bot=c.app.bot, callback=True)
            if chat_type == "group":
                data = update.to_dict()
                data["callback_query"]["message"]["chat"]["type"] = "group"
                update = Update.de_json(data, c.app.bot)
            await c.queue.put(update)
        await c.app.start()
        await asyncio.wait_for(c.queue.join(), 2)
        await c.app.stop()
    assert answer.await_count == (0 if chat_type == "group" else 1)
    notices = [call["parameters"] for call in c.request.calls if call["method"] == "sendMessage"]
    if failure == "expired" and chat_type == "private":
        assert len(notices) == 1 and notices[0]["chat_id"] == 202
        assert "Это действие не выполнено" in notices[0]["text"]
    else:
        assert notices == []
    assert handled.await_count == (0 if chat_type == "group" else 3) and not c.errors
    if chat_type == "group":
        reads.assert_not_called()  # Unsupported chats never enter the production queue.


@pytest.mark.asyncio
async def test_expired_busy_callback_fallback_failure_still_rejects_action(
        clocked, booking_scenario, monkeypatch):
    c = queued_application(clocked, booking_scenario.db, max_pending=0)
    handled = AsyncMock()
    c.app.add_handler(TypeHandler(Update, handled))
    answer = AsyncMock(side_effect=BadRequest("Query is too old and response timeout expired"))
    fallback = AsyncMock(side_effect=TimedOut("Synthetic"))
    monkeypatch.setattr(type(c.app.bot), "answer_callback_query", answer)
    monkeypatch.setattr(type(c.app.bot), "send_message", fallback)
    async with c.app:
        await c.queue.put(incoming(bot=c.app.bot, callback=True))
        await c.app.start()
        await asyncio.wait_for(c.queue.join(), 2)
        await c.app.stop()
    answer.assert_awaited_once()
    fallback.assert_awaited_once()
    handled.assert_not_awaited()
    assert not c.errors and c.queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("in_flight", [False, True])
async def test_queued_flood_is_limited_before_slow_work_and_other_users_reach_handlers(
        clocked, booking_scenario, in_flight):
    c = queued_application(clocked, booking_scenario.db)
    started, release = asyncio.Event(), asyncio.Event()
    handled, admin_at = [], []
    admin = settings.ADMIN_IDS[0]

    async def slow_action(update, _context):
        user = update.effective_user.id
        if user == 202:
            if in_flight and not started.is_set():
                started.set()
                await release.wait()  # Input keeps arriving while a Calendar call is suspended.
            clocked.now[0] += 2
        elif user == admin:
            admin_at.append(clocked.now[0])
        handled.append(user)
        await asyncio.sleep(0)

    c.app.add_handler(TypeHandler(Update, slow_action))
    async with c.app:
        if in_flight:
            await c.app.start()
            await c.queue.put(incoming(bot=c.app.bot))
            await asyncio.wait_for(started.wait(), 2)
        for seq in range(2, 102):
            await c.queue.put(incoming(sequence=seq, bot=c.app.bot, callback=bool(seq % 2)))
        await c.queue.put(incoming(admin, 200, bot=c.app.bot))
        await c.queue.put(incoming(303, 201, bot=c.app.bot))
        assert c.queue.qsize() == limits.MAX_PENDING_PER_USER + 3  # Work, one notice, two other users.
        assert c.queue.pending_count == limits.MAX_PENDING_PER_USER + 1
        if in_flight:
            release.set()
        else:
            await c.app.start()
        await asyncio.wait_for(c.queue.join(), 5)
        await c.app.stop()
    accepted = limits.MAX_PENDING_PER_USER + int(in_flight)
    assert handled == [202] * accepted + [admin, 303]
    assert admin_at == [2 * accepted]  # Previously: 100 actions / 200 simulated seconds.
    assert c.errors == [] and not c.request.unexpected
    assert c.queue.pending_count == 0 and not c.queue.pending and not c.queue.notices
    assert clocked.limiter.users[202].blocked_until == limits.LONG_PAUSE
    assert admin not in clocked.limiter.users
    notices = [call["parameters"] for call in c.request.calls
               if call["method"] in {"sendMessage", "answerCallbackQuery"}]
    assert len(notices) == 2  # One combined client warning and one therapist notice, not 100 replies.
    assert f"{limits.LONG_PAUSE - 2 * accepted} сек." in notices[0]["text"]
    assert notices[1]["chat_id"] == admin and notices[1]["protect_content"]


def test_arrival_rate_is_checked_even_with_a_large_pending_allowance(clocked):
    queue = limits.InteractionUpdateQueue(clocked.limiter, max_per_user=100)
    for seq in range(100):
        queue.put_nowait(incoming(sequence=seq))
    assert queue.pending_count == limits.BURST_LIMIT
    assert queue.qsize() == limits.BURST_LIMIT + 1
    assert len(queue.notices) == 1
    assert clocked.limiter.users[202].blocked_until == limits.LONG_PAUSE


@pytest.mark.asyncio
async def test_admitted_work_is_not_counted_twice_and_pause_expires(clocked, booking_scenario):
    c = queued_application(clocked, booking_scenario.db)
    handled = []

    async def reached(update, _context):
        handled.append(update.update_id)

    c.app.add_handler(TypeHandler(Update, reached))
    async with c.app:
        await c.app.start()
        for seq in range(limits.BURST_LIMIT):
            await c.queue.put(incoming(sequence=seq, bot=c.app.bot, callback=bool(seq % 2)))
            await asyncio.wait_for(c.queue.join(), 2)
        assert handled == list(range(limits.BURST_LIMIT))
        assert len(clocked.limiter.users[202].actions) == limits.BURST_LIMIT
        await c.queue.put(incoming(sequence=100, bot=c.app.bot))
        await asyncio.wait_for(c.queue.join(), 2)
        assert len(handled) == limits.BURST_LIMIT
        clocked.now[0] = limits.SHORT_PAUSE
        await c.queue.put(incoming(sequence=101, bot=c.app.bot))
        await asyncio.wait_for(c.queue.join(), 2)
        await c.app.stop()
    assert handled[-1] == 101 and len(handled) == limits.BURST_LIMIT + 1
    assert c.errors == []


@pytest.mark.asyncio
async def test_direct_processing_with_custom_queue_still_checks_limits(clocked, booking_scenario):
    c = queued_application(clocked, booking_scenario.db)
    handled = AsyncMock()
    c.app.add_handler(TypeHandler(Update, handled))
    burst(clocked.limiter)
    async with c.app:
        await c.app.process_update(incoming(bot=c.app.bot))
        handled.assert_not_awaited()
        await c.app.process_update(incoming(303, bot=c.app.bot))
        handled.assert_awaited_once()
    assert c.errors == []


@pytest.mark.asyncio
async def test_queue_capacity_bounds_notices_and_preserves_admin_and_stop_controls(clocked):
    queue = limits.InteractionUpdateQueue(clocked.limiter, max_pending=2, max_notices=2)
    for user in range(200, 300):
        await queue.put(incoming(user))
    assert queue.pending_count == 2 and len(queue.pending) == 2
    assert len(queue.notices) == 2 and queue.qsize() == 4
    assert all(state.blocked_until == 0 and state.violation_at == -float("inf")
               for state in clocked.limiter.users.values())
    admin, stop = incoming(settings.ADMIN_IDS[0]), object()
    await queue.put(admin)
    await queue.put(stop)
    drained = []
    while not queue.empty():
        drained.append(queue.get_nowait())
        queue.task_done()
    await asyncio.wait_for(queue.join(), 1)
    assert drained[-2] is admin and drained[-1] is stop
    assert not queue.pending and not queue.notices and queue.pending_count == 0
    assert queue.take_admission(drained[0]) is None


@pytest.mark.parametrize("kind", ["edited_message", "edited_channel_post", "edited_business_message"])
def test_edited_input_cannot_fill_the_queue_or_consume_a_limit(clocked, kind):
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    for seq in range(100):
        queue.put_nowait(incoming(sequence=seq, edited=kind))
    assert queue.empty() and not clocked.limiter.users


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_fails", [False, True])
async def test_expired_queued_notice_never_becomes_an_action(clocked, booking_scenario, monkeypatch, delivery_fails):
    c = queued_application(clocked, booking_scenario.db)
    handled = []

    async def reached(update, _context):
        handled.append(update.update_id)

    c.app.add_handler(TypeHandler(Update, reached))
    if delivery_fails:
        monkeypatch.setattr(type(c.app.bot), "send_message", AsyncMock(side_effect=TimedOut("Synthetic")))
        monkeypatch.setattr(type(c.app.bot), "answer_callback_query", AsyncMock(side_effect=TimedOut("Synthetic")))
    async with c.app:
        for seq in range(100):
            await c.queue.put(incoming(sequence=seq, bot=c.app.bot, callback=True))
        clocked.now[0] = limits.LONG_PAUSE + 1
        await c.app.start()
        # stop() must drain real pending tasks and the stop sentinel despite discarded input.
        await asyncio.wait_for(c.app.stop(), 5)
    assert handled == list(range(limits.MAX_PENDING_PER_USER))
    assert c.errors == []
    if not delivery_fails:
        notices = [call["parameters"] for call in c.request.calls if call["method"] == "answerCallbackQuery"]
        assert len(notices) == 1
        assert "Пауза закончилась" in notices[0]["text"] and len(notices[0]["text"]) <= 200
        assert notices[0]["show_alert"]


def test_production_guards_refuse_parallel_consumer_for_admission_queue(booking_scenario):
    app = (Application.builder().token("123:offline-test-token")
           .update_queue(limits.InteractionUpdateQueue()).concurrent_updates(2).build())
    with pytest.raises(ValueError, match="sequential"):
        main.register_update_guards(app, booking_scenario.db)


def sent_date(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


@pytest.mark.parametrize("delay", [0, 86400])
@pytest.mark.parametrize("fresh_callback_first", [False, True])
def test_delayed_ordinary_message_batch_is_busy_not_flood(clocked, delay, fresh_callback_first):
    clocked.now[0] = 100 + delay
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    if fresh_callback_first:
        queue.put_nowait(incoming(sequence=1000, callback=True, date=1))
    for sequence in range(21):
        queue.put_nowait(incoming(sequence=sequence, date=sequence * 3))
    state = clocked.limiter.users[202]
    assert state.blocked_until == 0 and state.violation_at == -float("inf")
    assert not state.long_pause and len(state.actions) == 21 + int(fresh_callback_first)
    assert queue.pending_count == limits.MAX_PENDING_PER_USER
    assert queue.qsize() == limits.MAX_PENDING_PER_USER + 1
    assert isinstance(queue.notices[202].decision, limits.Busy)


@pytest.mark.parametrize("sent", [[10] * 21, [*range(60), 59]])
def test_genuine_flood_in_old_batch_is_still_limited(clocked, sent):
    clocked.now[0] = 1000
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    for sequence, timestamp in enumerate(sent):
        queue.put_nowait(incoming(sequence=sequence, date=timestamp))
        if sequence < len(sent) - 1:
            assert clocked.limiter.users[202].blocked_until == 0
    assert queue.notices[202].decision == limits.Limited(limits.SHORT_PAUSE, True)
    assert clocked.limiter.users[202].blocked_until == 1000 + limits.SHORT_PAUSE
    assert queue.pending_count == limits.MAX_PENDING_PER_USER


@pytest.mark.parametrize("count,last,blocked", [(20, 9.999, True), (20, 10, False),
                                               (60, 59.999, True), (60, 60, False)])
def test_message_send_time_window_boundaries(clocked, count, last, blocked):
    clocked.now[0] = 1000
    for index in range(count):
        timestamp = 0 if count == 20 else index
        assert clocked.limiter.check(202, message_date=sent_date(timestamp)) is None
    decision = clocked.limiter.check(202, message_date=sent_date(last))
    assert isinstance(decision, limits.Limited) is blocked
    assert clocked.limiter.users[202].blocked_until == (1030 if blocked else 0)


def test_out_of_order_messages_do_not_merge_adjacent_burst_windows(clocked):
    clocked.now[0] = 100
    for timestamp in [*[0] * 10, *[19] * 10, 9.5]:
        assert clocked.limiter.check(202, message_date=sent_date(timestamp)) is None
    assert len(clocked.limiter.users[202].actions) == 21


def test_fresh_callbacks_ignore_keyboard_date_and_mix_with_fresh_messages(clocked):
    clocked.now[0] = 100
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    for sequence in range(20):
        queue.put_nowait(incoming(sequence=sequence, callback=bool(sequence % 2),
                                  date=1 if sequence % 2 else 100))
        assert clocked.limiter.users[202].blocked_until == 0
    queue.put_nowait(incoming(sequence=21, callback=True, date=1))
    assert queue.notices[202].decision == limits.Limited(limits.SHORT_PAUSE, True)


def test_fresh_callback_evidence_survives_an_interleaved_ordinary_backlog(clocked):
    clocked.now[0] = 100
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    for sequence in range(10):
        queue.put_nowait(incoming(sequence=1000 + sequence, callback=True, date=1))
    for sequence in range(21):
        queue.put_nowait(incoming(sequence=sequence, date=sequence * 3))
    for sequence in range(10):
        queue.put_nowait(incoming(sequence=2000 + sequence, callback=True, date=1))
        assert clocked.limiter.users[202].blocked_until == 0
    queue.put_nowait(incoming(sequence=3000, callback=True, date=1))
    assert queue.notices[202].decision == limits.Limited(limits.SHORT_PAUSE, True)


@pytest.mark.parametrize("threshold,spacing", [(limits.BURST_LIMIT, 0), (limits.WINDOW_LIMIT, 1)])
def test_long_ordinary_backlog_cannot_evict_fresh_burst_or_minute_evidence(clocked, threshold, spacing):
    queue = limits.InteractionUpdateQueue(clocked.limiter)
    for sequence in range(threshold):
        clocked.now[0] = 1000 + sequence * spacing
        queue.put_nowait(incoming(sequence=1000 + sequence, callback=True, date=1))
    for sequence in range(100):
        queue.put_nowait(incoming(sequence=sequence, date=sequence * 3))
        assert clocked.limiter.users[202].blocked_until == 0
    queue.put_nowait(incoming(sequence=3000, callback=True, date=1))
    assert queue.notices[202].decision == limits.Limited(limits.SHORT_PAUSE, True)
    assert clocked.limiter.users[202].blocked_until == clocked.now[0] + limits.SHORT_PAUSE


def test_long_ordinary_backlog_cannot_evict_rejected_fresh_flood_evidence(clocked):
    clocked.now[0] = 1000
    burst(clocked.limiter)
    for _ in range(limits.BURST_LIMIT - 1):
        assert clocked.limiter.check(202).retry_after == limits.SHORT_PAUSE
    for timestamp in range(0, 300, 3):
        decision = clocked.limiter.check(202, message_date=sent_date(timestamp))
        assert decision.retry_after == limits.SHORT_PAUSE and not decision.notify_admin
    assert list(clocked.limiter.users[202].rejected) == [1000] * (limits.BURST_LIMIT - 1)
    decision = clocked.limiter.check(202)
    assert decision.retry_after == limits.LONG_PAUSE and decision.notify_admin


def test_ordinary_backlog_during_short_pause_does_not_escalate_but_real_spam_does(clocked):
    clocked.now[0] = 100
    burst(clocked.limiter)
    for timestamp in range(0, 63, 3):
        decision = clocked.limiter.check(202, message_date=sent_date(timestamp))
        assert decision.retry_after == limits.SHORT_PAUSE and not decision.notify_admin
    assert len(clocked.limiter.users[202].rejected) == limits.BURST_LIMIT - 1
    for _ in range(limits.BURST_LIMIT):
        decision = clocked.limiter.check(202, message_date=sent_date(80))
    assert decision.retry_after == limits.LONG_PAUSE and decision.notify_admin
    assert clocked.limiter.users[202].blocked_until == 400


def test_many_spaced_backlog_messages_keep_only_bounded_history(clocked):
    clocked.now[0] = 5000
    for timestamp in range(0, 3000, 3):
        assert clocked.limiter.check(202, message_date=sent_date(timestamp)) is None
    state = clocked.limiter.users[202]
    assert len(state.actions) == limits.WINDOW_LIMIT and not state.rejected
    assert state.seen_at == 5000
    clocked.now[0] += limits.HISTORY_SECONDS
    assert clocked.limiter.check(303) is None
    assert 202 not in clocked.limiter.users


class InvalidTimezone(tzinfo):
    def utcoffset(self, _date):
        raise ValueError("Synthetic invalid timezone")


@pytest.mark.parametrize("message_date", [None, "invalid", datetime(2026, 1, 1),
                                         datetime(2026, 1, 1, tzinfo=InvalidTimezone()),
                                         datetime(2099, 1, 1, tzinfo=timezone.utc)])
def test_unusable_or_future_message_dates_cannot_bypass_fresh_limits(clocked, message_date):
    clocked.now[0] = 100
    for _ in range(limits.BURST_LIMIT):
        assert clocked.limiter.check(202, message_date=message_date) is None
    decision = clocked.limiter.check(202, message_date=message_date)
    assert decision.retry_after == limits.SHORT_PAUSE
    assert clocked.limiter.users[202].blocked_until == 130


def test_wall_clock_changes_do_not_shift_action_history_or_pause_deadlines():
    now, wall = [0], [10000]
    wall_clock = Mock(side_effect=lambda: wall[0])
    limiter = limits.InteractionLimiter(clock=lambda: now[0], wall_clock=wall_clock)
    for received, sent, adjustment in [(10, 10000, 0), (30, 10020, 3600), (50, 10040, -3600)]:
        now[0], wall[0] = received, sent + adjustment
        assert limiter.check(202, message_date=sent_date(sent)) is None
    assert list(limiter.users[202].actions) == [0, 20, 40]
    wall_clock.assert_called_once()
    for _ in range(limits.BURST_LIMIT):
        limiter.check(202, message_date=sent_date(10040))
    assert limiter.users[202].blocked_until == 80


@pytest.mark.asyncio
async def test_direct_guard_uses_message_send_dates_too(clocked):
    clocked.now[0] = 100
    guard = limits.build_interaction_limit_handler(clocked.limiter)
    update, context, send = scenario()
    for timestamp in range(0, 63, 3):
        update.message.date = sent_date(timestamp)
        await guard.callback(update, context)
    send.assert_not_awaited()
    assert clocked.limiter.users[202].blocked_until == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True])
@pytest.mark.parametrize("recipient", ["user", "admin"])
async def test_flood_guard_propagates_task_cancellation_during_notice(clocked, callback, recipient):
    update, context, send = scenario(callback=callback)
    if recipient == "admin":
        burst(clocked.limiter)
        for _ in range(limits.BURST_LIMIT - 1):
            clocked.limiter.check(202)
        send = context.bot.send_message
    else:
        for _ in range(limits.BURST_LIMIT):
            clocked.limiter.check(202)
    started = asyncio.Event()

    async def hung_delivery(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    send.side_effect = hung_delivery
    guard = limits.build_interaction_limit_handler(clocked.limiter)
    task = asyncio.create_task(guard.callback(update, context))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert task.cancelled()
        assert not context.bot_data["db"].mock_calls
        assert not context.bot_data["scheduler_service"].mock_calls
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_unexpected_flood_notice_error_is_still_fail_closed(clocked):
    update, context, send = scenario(callback=True)
    for _ in range(limits.BURST_LIMIT):
        clocked.limiter.check(202)
    send.side_effect = RuntimeError("Synthetic delivery failure")
    with pytest.raises(ApplicationHandlerStop):
        await limits.build_interaction_limit_handler(clocked.limiter).callback(update, context)
