"""Durable outbox tests use temporary SQLite and mocked Telegram only."""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic import command
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.exc import OperationalError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden, NetworkError, RetryAfter

from appointment_bot.database import Database
from appointment_bot.database_models import BlockedUser, Client, NotificationOutbox, PendingReschedule
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.notifications import NotificationService
from scenario_support import _clone_scenario_database


@pytest.fixture
def outbox(tmp_path, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "notifications.sqlite3")
    with db.get_session() as session:
        session.add(Client(chat_id=101, name="Synthetic notification client"))
        session.commit()
    now = [2_000_000_000]
    service = NotificationService(db, clock=lambda: now[0], lease_seconds=60)
    try:
        yield db, now, service
    finally:
        db.engine.dispose()


def notification(db, key):
    with db.get_session() as session:
        row = session.get(NotificationOutbox, key)
        return {column.name: getattr(row, column.name) for column in NotificationOutbox.__table__.columns}


@pytest.mark.parametrize("recipient_id,subject_id", [(101, None), (101, 101), (101, 202), (1001, 101), (1001, None)])
def test_delivery_guard_projects_one_fresh_read_without_message_or_profile_bodies(outbox, recipient_id, subject_id):
    db, _, service = outbox
    with db.get_session() as session:
        session.add(Client(chat_id=202, name="Synthetic subject"))
        session.commit()
    key = service.enqueue("booking:projected-guard", recipient_id, "Private body", subject_id=subject_id)
    claimed = service._claim(key)
    columns = []

    def read(connection, cursor, statement, parameters, context, executemany):
        if cursor.description is not None:
            columns.append([column[0] for column in cursor.description])

    sqlalchemy_event.listen(db.engine, "after_cursor_execute", read)
    try:
        assert service._suppression_reason(claimed) is None
    finally:
        sqlalchemy_event.remove(db.engine, "after_cursor_execute", read)
    assert len(columns) == 1
    assert len(columns[0]) == 5
    assert not {"text", "markup_json", "name", "telegram_contact"}.intersection(columns[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["missing", "unavailable", "stale", "blocked", "deleted", "off", "valid"])
async def test_typed_offer_validates_before_send_and_rechecks_after_await(outbox, outcome, monkeypatch):
    db, now, service = outbox
    key = service.enqueue("waitlist:synthetic", 101, "Private offer", subject_id=101)
    guard_reads = []
    original_guard = service._suppression_reason

    def guarded_read(row):
        reads = []

        def record(connection, cursor, statement, parameters, context, executemany):
            if cursor.description is not None:
                reads.append(True)

        sqlalchemy_event.listen(db.engine, "after_cursor_execute", record)
        try:
            return original_guard(row)
        finally:
            sqlalchemy_event.remove(db.engine, "after_cursor_execute", record)
            guard_reads.append(len(reads))

    monkeypatch.setattr(service, "_suppression_reason", guarded_read)

    async def validate(row):
        assert row["key"] == key
        await asyncio.sleep(0)
        if outcome == "unavailable":
            raise RuntimeError("Private Calendar details must not be logged")
        if outcome in ("blocked", "deleted", "off"):
            with db.get_session() as session:
                if outcome == "blocked":
                    session.add(BlockedUser(chat_id=101, blocked_by=1001))
                elif outcome == "deleted":
                    session.delete(session.get(Client, 101))
                else:
                    row = session.get(NotificationOutbox, key)
                    row.status, row.text, row.lease_token = "suppressed", "", None
                session.commit()
        return outcome != "stale"

    if outcome != "missing":
        service.register_validator("waitlist", validate)
    bot = SimpleNamespace(send_message=AsyncMock())
    result = await service.deliver(bot)
    stored = notification(db, key)
    if outcome in ("missing", "unavailable"):
        assert result["retry"] == 1
        assert stored["status"] == "pending"
        assert stored["error_category"] == "validation"
    elif outcome == "valid":
        assert result["sent"] == 1
        bot.send_message.assert_awaited_once()
    else:
        assert result["suppressed"] == 1
        assert stored["status"] == "suppressed"
        assert stored["text"] == ""
    if outcome != "valid":
        bot.send_message.assert_not_awaited()
    assert guard_reads == [1] * (1 if outcome in ("missing", "unavailable", "stale") else 2)


@pytest.mark.parametrize("change,expected", [
    ("missing", "cancelled"), ("pending", "cancelled"), ("reclaimed", "cancelled"),
    ("blocked", "recipient_blocked"), ("recipient_deleted", "recipient_deleted"),
    ("subject_deleted", "subject_deleted"), ("unchanged", None),
])
def test_delivery_guard_reloads_current_lease_access_and_subject(outbox, change, expected):
    db, _, service = outbox
    with db.get_session() as session:
        session.add(Client(chat_id=202, name="Synthetic subject"))
        session.commit()
    key = service.enqueue("booking:fresh-guard", 101, "Private body", subject_id=202)
    claimed = service._claim(key)
    assert service._suppression_reason(claimed) is None

    with db.get_session() as session:
        if change == "missing":
            session.delete(session.get(NotificationOutbox, key))
        elif change == "pending":
            session.get(NotificationOutbox, key).status = "pending"
        elif change == "reclaimed":
            session.get(NotificationOutbox, key).lease_token = "new-owner"
        elif change == "blocked":
            session.add(BlockedUser(chat_id=101, blocked_by=1001))
        elif change in ("recipient_deleted", "subject_deleted"):
            session.delete(session.get(Client, 101 if change == "recipient_deleted" else 202))
        session.commit()

    assert service._suppression_reason(claimed) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_after_validation", [False, True])
async def test_delivery_guard_database_failure_never_sends_and_keeps_recovery(outbox, fail_after_validation):
    db, now, service = outbox
    key = service.enqueue("waitlist:guard-read-failure", 101, "Synthetic offer", subject_id=101)
    validation_finished = []

    async def validate(row):
        await asyncio.sleep(0)
        validation_finished.append(True)
        return True

    service.register_validator("waitlist", validate)

    def fail_guard(connection, cursor, statement, parameters, context, executemany):
        if (statement.startswith("SELECT notification_outbox.status, notification_outbox.lease_token")
                and bool(validation_finished) == fail_after_validation):
            raise OperationalError("synthetic guard read", {}, RuntimeError("synthetic unavailable database"))

    bot = SimpleNamespace(send_message=AsyncMock())
    sqlalchemy_event.listen(db.engine, "before_cursor_execute", fail_guard)
    try:
        if fail_after_validation:
            assert (await service.deliver(bot, key=key))["retry"] == 1
        else:
            with pytest.raises(OperationalError):
                await service.deliver(bot, key=key)
    finally:
        sqlalchemy_event.remove(db.engine, "before_cursor_execute", fail_guard)
    bot.send_message.assert_not_awaited()
    assert not service.is_running
    now[0] += service.lease_seconds + service.retry_base_seconds
    assert (await service.deliver(bot, key=key))["sent"] == 1
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_failure_survives_restart_and_deduplicates_without_overwriting(outbox):
    db, now, service = outbox
    key = service.enqueue("booking:synthetic", 101, "Original confirmation", subject_id=101)
    assert service.enqueue(key, 101, "Repeated confirmation", subject_id=101) == key
    assert notification(db, key)["text"] == "Original confirmation"
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=NetworkError("private content")))
    assert (await service.deliver(bot))["retry"] == 1
    assert notification(db, key)["due_at"] == now[0] + 30

    db.engine.dispose()
    reopened = Database(str(db.engine.url))
    try:
        restored = NotificationService(reopened, clock=lambda: now[0])
        bot.send_message = AsyncMock()
        assert not any((await restored.deliver(bot)).values())
        now[0] += 30
        assert (await restored.deliver(bot))["sent"] == 1
        assert not any((await restored.deliver(bot)).values())
        restored.enqueue(key, 101, "Another repeat", subject_id=101)
        assert not any((await restored.deliver(bot)).values())
        bot.send_message.assert_awaited_once_with(chat_id=101, text="Original confirmation")
    finally:
        reopened.engine.dispose()


def test_enqueue_joins_caller_transaction_and_rejects_wrong_target(outbox):
    db, _, service = outbox
    with db.get_session() as session:
        service.enqueue("move:rollback", 101, "Uncommitted", subject_id=101, session=session)
        assert session.get(NotificationOutbox, "move:rollback") is not None
        session.rollback()
    assert service.summary()["pending"] == 0
    service.enqueue("booking:target", 101, "Confirmation", subject_id=101)
    with pytest.raises(ValueError, match="different recipient or subject"):
        service.enqueue("booking:target", 202, "Different client", subject_id=101)
    assert notification(db, "booking:target")["recipient_id"] == 101


@pytest.mark.parametrize("recipient_id,is_client", [(101, True), (1001, False)])
def test_enqueue_reads_only_current_recipient_evidence(outbox, recipient_id, is_client):
    db, _, service = outbox
    operations = []

    def read(connection, cursor, statement, parameters, context, executemany):
        operations.append((context.isinsert, [column[0] for column in cursor.description or ()]))

    sqlalchemy_event.listen(db.engine, "after_cursor_execute", read)
    try:
        with db.get_session() as session, session.begin():
            key = service.enqueue("booking:scalar-enqueue", recipient_id, "Private body",
                                  subject_id=101, session=session)
            assert not session.identity_map
    finally:
        sqlalchemy_event.remove(db.engine, "after_cursor_execute", read)
    assert operations == [(True, [])]
    assert notification(db, key)["recipient_is_client"] == int(is_client)


@pytest.mark.parametrize("change", ["create", "delete"])
def test_enqueue_flushes_pending_profile_changes_and_preserves_rollback(outbox, change):
    db, _, service = outbox
    recipient_id = 202 if change == "create" else 101
    with db.get_session() as session:
        if change == "create":
            session.add(Client(chat_id=recipient_id, name="Synthetic new client"))
        else:
            session.delete(session.get(Client, recipient_id))
        key = service.enqueue("booking:profile-transaction", recipient_id, "Synthetic body", session=session)
        assert session.get(NotificationOutbox, key).recipient_is_client == int(change == "create")
        session.rollback()
    with db.get_session() as session:
        assert session.get(NotificationOutbox, key) is None
        assert (session.get(Client, recipient_id) is not None) == (change == "delete")


@pytest.mark.parametrize("changed_field", ["recipient_id", "subject_id"])
def test_enqueue_rejects_current_target_collision_even_with_cached_outbox_row(outbox, changed_field):
    db, _, service = outbox
    key = service.enqueue("booking:cached-target", 101, "Original body", subject_id=101)
    with db.get_session() as session:
        cached = session.get(NotificationOutbox, key)
        # Core writes do not refresh ORM instances already held by this caller.
        session.execute(NotificationOutbox.__table__.update().where(
            NotificationOutbox.key == key,
        ).values(**{changed_field: 202}))
        assert getattr(cached, changed_field) == 101
        with pytest.raises(ValueError, match="different recipient or subject"):
            service.enqueue(key, 101, "Repeated body", subject_id=101, session=session)
        session.rollback()
    assert notification(db, key)["text"] == "Original body"


@pytest.mark.asyncio
@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("state", ["empty", "future", "live_lease", "sent", "failed", "suppressed"])
async def test_idle_delivery_reads_once_without_taking_a_write_lock(outbox, keyed, state):
    db, now, service = outbox
    key = "booking:idle"
    if state != "empty":
        service.enqueue(key, 101, "Synthetic body")
        with db.get_session() as session, session.begin():
            row = session.get(NotificationOutbox, key)
            if state == "future":
                row.due_at = now[0] + 1
            elif state == "live_lease":
                row.status, row.lease_token, row.lease_until = "sending", "other-worker", now[0] + 1
            else:
                row.status = state
    statements = []

    def executed(connection, cursor, statement, parameters, context, executemany):
        statements.append((len(cursor.description or ()), context.isinsert or context.isupdate or context.isdelete))

    sqlalchemy_event.listen(db.engine, "after_cursor_execute", executed)
    bot = SimpleNamespace(send_message=AsyncMock())
    try:
        assert not any((await service.deliver(bot, key=key if keyed else None)).values())
    finally:
        sqlalchemy_event.remove(db.engine, "after_cursor_execute", executed)
    assert statements == [(1, False)]
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("state", ["pending", "sending"])
async def test_due_exhausted_rows_still_become_terminal_after_idle_check(outbox, keyed, state):
    db, now, service = outbox
    key = service.enqueue("booking:exhausted", 101, "Synthetic body")
    with db.get_session() as session, session.begin():
        row = session.get(NotificationOutbox, key)
        row.status, row.attempts = state, service.max_attempts
        if state == "sending":
            row.lease_token, row.lease_until = "crashed-worker", now[0]
    bot = SimpleNamespace(send_message=AsyncMock())
    assert not any((await service.deliver(bot, key=key if keyed else None)).values())
    stored = notification(db, key)
    assert (stored["status"], stored["error_category"], stored["lease_token"], stored["lease_until"]) == (
        "failed", "attempts_exhausted", None, None,
    )
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_service_instances_share_atomic_delivery_lease(outbox):
    db, now, service = outbox
    service.enqueue("booking:concurrent", 101, "Single delivery", subject_id=101)
    service.enqueue("cancellation:later", 101, "Later delivery", subject_id=101)
    entered, release = asyncio.Event(), asyncio.Event()

    async def sending(**kwargs):
        entered.set()
        await release.wait()

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=sending))
    other = NotificationService(db, clock=lambda: now[0])
    first = asyncio.create_task(service.deliver(bot, key="booking:concurrent"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert service.is_running
        assert not any((await other.deliver(bot)).values())
        assert not other.acknowledge("booking:concurrent")
    finally:
        release.set()
        assert (await asyncio.wait_for(first, timeout=2))["sent"] == 1
    assert not service.is_running
    bot.send_message.assert_awaited_once()
    assert (await other.deliver(bot))["sent"] == 1
    assert bot.send_message.await_args.kwargs["text"] == "Later delivery"


@pytest.mark.asyncio
async def test_crashed_sender_recovers_only_after_lease_expiry(outbox):
    db, now, service = outbox
    key = service.enqueue("move:crashed", 101, "Recovery confirmation", subject_id=101)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await service.deliver(bot)
    assert not service.is_running
    assert notification(db, key)["status"] == "sending"
    db.engine.dispose()
    reopened = Database(str(db.engine.url))
    try:
        restored = NotificationService(reopened, clock=lambda: now[0])
        bot.send_message = AsyncMock()
        now[0] += 59
        assert not any((await restored.deliver(bot)).values())
        now[0] += 1
        assert (await restored.deliver(bot))["sent"] == 1
        assert notification(reopened, key)["attempts"] == 2
        bot.send_message.assert_awaited_once()
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_slow_validator_renews_lease_before_telegram_can_yield_to_other_sender(outbox):
    db, now, service = outbox
    key = service.enqueue("waitlist:slow-calendar", 101, "Synthetic offer", subject_id=101)
    other = NotificationService(db, clock=lambda: now[0])

    async def slow_validator(row):
        now[0] += service.lease_seconds + 1
        return True

    async def current_validator(row):
        return True

    service.register_validator("waitlist", slow_validator)
    other.register_validator("waitlist", current_validator)
    competing_results = []

    async def sending(**kwargs):
        if not competing_results:
            competing_results.append(None)
            competing_results[0] = await other.deliver(bot, key=key)

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=sending))
    result = await service.deliver(bot, key=key)
    bot.send_message.assert_awaited_once()
    assert result["sent"] == 1
    assert not any(competing_results[0].values())
    assert notification(db, key)["attempts"] == 1


@pytest.mark.asyncio
async def test_finished_old_validator_cannot_renew_or_finish_reclaimed_lease(outbox):
    db, now, service = outbox
    key = service.enqueue("waitlist:reclaimed", 101, "Synthetic offer", subject_id=101)
    other = NotificationService(db, clock=lambda: now[0])
    reclaimed = []

    async def old_validator(row):
        now[0] += service.lease_seconds + 1
        claimed = other._claim(key)
        assert claimed["lease_token"] != row["lease_token"]
        reclaimed.append(notification(db, key))
        return True

    service.register_validator("waitlist", old_validator)
    other.register_validator("waitlist", AsyncMock(return_value=True))
    bot = SimpleNamespace(send_message=AsyncMock())
    assert (await service.deliver(bot, key=key))["suppressed"] == 1
    assert notification(db, key) == reclaimed[0]
    bot.send_message.assert_not_awaited()
    # If the new claimant also stops, normal bounded crash recovery still works.
    now[0] += other.lease_seconds
    assert (await other.deliver(bot, key=key))["sent"] == 1
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["suppressed", "deleted"])
async def test_lease_renewal_cannot_revive_queue_changed_after_final_guard(outbox, monkeypatch, change):
    db, _, service = outbox
    key = service.enqueue("waitlist:removed-before-renewal", 101, "Synthetic offer", subject_id=101)
    service.register_validator("waitlist", AsyncMock(return_value=True))
    original_renew = service._renew_lease

    def queue_changed(row):
        if change == "suppressed":
            service.suppress_subject(101)
        else:
            with db.get_session() as session:
                session.delete(session.get(NotificationOutbox, key))
                session.commit()
        return original_renew(row)

    monkeypatch.setattr(service, "_renew_lease", queue_changed)
    bot = SimpleNamespace(send_message=AsyncMock())
    assert (await service.deliver(bot, key=key))["suppressed"] == 1
    bot.send_message.assert_not_awaited()
    with db.get_session() as session:
        stored = session.get(NotificationOutbox, key)
        if change == "deleted":
            assert stored is None
        else:
            assert (stored.status, stored.text, stored.lease_token, stored.lease_until) == ("suppressed", "", None, None)


@pytest.mark.asyncio
async def test_lease_renewal_sql_failure_never_sends_and_fresh_worker_can_retry(outbox, caplog):
    db, now, service = outbox
    key = service.enqueue("waitlist:renewal-db-failure", 101, "Synthetic offer", subject_id=101)
    service.register_validator("waitlist", AsyncMock(return_value=True))
    failures = []

    def fail_renewal(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE notification_outbox SET lease_until=") and not failures:
            failures.append(True)
            raise OperationalError("synthetic-private-update", {"body": "synthetic-private-body"}, RuntimeError("driver"))

    sqlalchemy_event.listen(db.engine, "before_cursor_execute", fail_renewal)
    bot = SimpleNamespace(send_message=AsyncMock())
    try:
        assert (await service.deliver(bot, key=key))["retry"] == 1
    finally:
        sqlalchemy_event.remove(db.engine, "before_cursor_execute", fail_renewal)
    assert failures == [True]
    bot.send_message.assert_not_awaited()
    stored = notification(db, key)
    assert (stored["status"], stored["error_category"]) == ("pending", "validation")
    assert "synthetic-private" not in caplog.text
    now[0] = stored["due_at"]
    other = NotificationService(db, clock=lambda: now[0])
    other.register_validator("waitlist", AsyncMock(return_value=True))
    assert (await other.deliver(bot, key=key))["sent"] == 1
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_after_and_exponential_backoff_are_persisted_and_bounded(outbox):
    db, now, _ = outbox
    service = NotificationService(db, clock=lambda: now[0], max_attempts=3)
    key = service.enqueue("recurring:retry", 101, "Retry message")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RetryAfter(datetime.timedelta(seconds=90))))
    assert (await service.deliver(bot))["retry"] == 1
    assert notification(db, key)["due_at"] == now[0] + 91
    now[0] += 91
    bot.send_message.side_effect = NetworkError("sensitive")
    assert (await service.deliver(bot))["retry"] == 1
    assert notification(db, key)["due_at"] == now[0] + 60
    now[0] += 60
    assert (await service.deliver(bot))["failed"] == 1
    now[0] += 86400
    assert not any((await service.deliver(bot)).values())
    assert bot.send_message.await_count == 3


@pytest.mark.asyncio
async def test_crash_on_last_attempt_becomes_terminal_instead_of_retrying_forever(outbox):
    db, now, _ = outbox
    service = NotificationService(db, clock=lambda: now[0], max_attempts=1, lease_seconds=5)
    key = service.enqueue("booking:last-attempt", 101, "Confirmation")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await service.deliver(bot)
    now[0] += 5
    bot.send_message.reset_mock(side_effect=True)
    await service.deliver(bot)
    assert notification(db, key)["status"] == "failed"
    assert notification(db, key)["error_category"] == "attempts_exhausted"
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,category", [
    (Forbidden("sensitive token and client details"), "forbidden"),
    (RuntimeError("sensitive token and client details"), "unexpected"),
])
async def test_errors_are_sanitized_and_forbidden_is_terminal(outbox, caplog, error, category):
    db, now, _ = outbox
    service = NotificationService(db, clock=lambda: now[0], max_attempts=1)
    key = service.enqueue("booking:error", 101, "Sensitive notification body")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
    assert (await service.deliver(bot))["failed"] == 1
    now[0] += 10000
    await service.deliver(bot)
    bot.send_message.assert_awaited_once()
    assert notification(db, key)["error_category"] == category
    assert service.list_failed() == [dict(
        kind="booking", recipient_id=101, attempts=1, error_category=category,
        updated_at=now[0] - 10000,
    )]
    assert "sensitive" not in caplog.text.lower()
    assert "Sensitive notification body" not in str(service.list_failed())


@pytest.mark.asyncio
async def test_blocked_recipient_suppressed_but_admin_receives_blocked_subject_notice(outbox):
    db, _, service = outbox
    service.enqueue("booking:client", 101, "Client confirmation", subject_id=101)
    service.enqueue("booking:admin", 1001, "Admin confirmation", subject_id=101)
    with db.get_session() as session:
        session.add(BlockedUser(chat_id=101, blocked_by=1001))
        session.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    result = await service.deliver(bot)
    assert (result["sent"], result["suppressed"]) == (1, 1)
    assert notification(db, "booking:client")["text"] == ""
    bot.send_message.assert_awaited_once_with(chat_id=1001, text="Admin confirmation")


@pytest.mark.asyncio
async def test_deleted_subject_and_deleted_profile_recipient_are_not_contacted(outbox):
    db, _, service = outbox
    service.enqueue("booking:admin", 1001, "Subject private data", subject_id=101)
    service.enqueue("booking:recipient", 101, "Recipient private data")
    with db.get_session() as session:
        session.delete(session.get(Client, 101))
        session.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    assert (await service.deliver(bot))["suppressed"] == 2
    bot.send_message.assert_not_awaited()
    assert notification(db, "booking:admin")["text"] == ""


def test_suppress_subject_scrubs_body_with_deletion_transaction_and_keeps_dedupe(outbox):
    db, _, service = outbox
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Synthetic", callback_data="synthetic")]])
    key = service.enqueue("move:privacy", 1001, "Private client data", subject_id=101, reply_markup=markup)
    with db.get_session() as session:
        assert service.suppress_subject(101, session=session) == 1
        session.rollback()
    assert notification(db, key)["status"] == "pending"
    with db.get_session() as session:
        service.suppress_subject(101, session=session)
        session.delete(session.get(Client, 101))
        session.commit()
    service.enqueue(key, 1001, "Repeated private data", subject_id=101)
    row = notification(db, key)
    assert (row["status"], row["text"], row["markup_json"]) == ("suppressed", "", None)


@pytest.mark.asyncio
async def test_markup_roundtrip_acknowledgement_and_retention_preserve_dedupe(outbox):
    db, now, service = outbox
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Synthetic", callback_data="synthetic")]])
    key = service.enqueue("booking:markup", 101, "Confirmation", reply_markup=markup)
    bot = SimpleNamespace(send_message=AsyncMock())
    assert (await service.deliver(bot))["sent"] == 1
    assert bot.send_message.await_args.kwargs["reply_markup"].to_dict() == markup.to_dict()
    assert not service.acknowledge(key)
    service.enqueue("move:ui", 101, "Shown in UI")
    assert service.acknowledge("move:ui")
    await service.deliver(bot)
    assert bot.send_message.await_count == 1
    now[0] += 29 * 86400
    assert service.cleanup(retention_days=1) == 0
    now[0] += 86400
    assert service.cleanup() == 2
    service.enqueue(key, 101, "Repeat after cleanup")
    assert notification(db, key)["text"] == ""
    assert not any((await service.deliver(bot)).values())


@pytest.mark.asyncio
async def test_due_batch_is_bounded(outbox):
    db, now, _ = outbox
    service = NotificationService(db, clock=lambda: now[0], batch_size=2)
    for number in range(3):
        service.enqueue(f"booking:batch-{number}", 101, "Synthetic batch item")
    bot = SimpleNamespace(send_message=AsyncMock())
    assert (await service.deliver(bot))["sent"] == 2
    assert service.summary()["pending"] == 1


@pytest.mark.asyncio
async def test_same_second_booking_cancel_rebooking_notifications_keep_insertion_order_after_restart(outbox):
    db, now, service = outbox
    messages = [
        ("booking:z-first", "First appointment booked"),
        ("cancellation:a-second", "First appointment cancelled"),
        ("booking:m-third", "New appointment booked"),
    ]
    for key, text in messages:
        service.enqueue(key, 101, text)
    assert len({notification(db, key)["created_at"] for key, _ in messages}) == 1
    db.engine.dispose()
    reopened = Database(str(db.engine.url))
    try:
        restored = NotificationService(reopened, clock=lambda: now[0])
        bot = SimpleNamespace(send_message=AsyncMock())
        # Immediate delivery by key must obey the same predecessor barrier.
        assert not any((await restored.deliver(bot, key=messages[-1][0])).values())
        assert (await restored.deliver(bot))["sent"] == 3
        assert [call.kwargs["text"] for call in bot.send_message.await_args_list] == [text for _, text in messages]
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_earlier_retry_blocks_newer_recipient_messages_but_other_recipient_continues(outbox):
    db, now, service = outbox
    service.enqueue("booking:z-first", 101, "First confirmation")
    service.enqueue("cancellation:a-next", 101, "Later cancellation")
    service.enqueue("booking:b-other", 202, "Other recipient")

    async def send(**kwargs):
        if kwargs["text"] == "First confirmation":
            raise NetworkError("synthetic temporary failure")

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send))
    result = await service.deliver(bot)
    assert (result["sent"], result["retry"]) == (1, 1)
    assert [call.kwargs["text"] for call in bot.send_message.await_args_list] == ["First confirmation", "Other recipient"]
    assert notification(db, "cancellation:a-next")["attempts"] == 0
    assert not any((await service.deliver(bot, key="cancellation:a-next")).values())
    now[0] += 30
    bot.send_message = AsyncMock()
    assert (await service.deliver(bot))["sent"] == 2
    assert [call.kwargs["text"] for call in bot.send_message.await_args_list] == ["First confirmation", "Later cancellation"]


@pytest.mark.asyncio
async def test_retry_after_stops_current_batch_without_attempting_other_recipients(outbox):
    db, _, service = outbox
    for number in range(3):
        service.enqueue(f"booking:throttled-{number}", 101, "Synthetic batch item")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RetryAfter(90)))
    result = await service.deliver(bot)
    assert result["retry"] == 1
    bot.send_message.assert_awaited_once()
    assert not service.is_running
    assert [notification(db, f"booking:throttled-{number}")["attempts"] for number in range(3)] == [1, 0, 0]


def test_migration_preserves_profiles_and_active_reschedules_and_refuses_pending_downgrade(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'old.sqlite3').as_posix()}")
    try:
        upgrade_database(db.engine, "0005_pending_reschedules")
        # Historical schemas must be seeded without today's Client ORM or
        # notification service, which legitimately use newer profile columns.
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO clients (chat_id,name) VALUES (?,?)", (101, "Existing synthetic profile"),
            )
            connection.exec_driver_sql(
                "INSERT INTO pending_reschedules (chat_id,payload) VALUES (?,?)", (101, '{"synthetic": true}'),
            )
        # Isolate the earlier notification downgrade guard from newer data guards.
        upgrade_database(db.engine, "0011_therapist_workspace")
        assert current_revision(db.engine) == "0011_therapist_workspace"
        with db.engine.begin() as connection:
            assert connection.exec_driver_sql("SELECT name FROM clients WHERE chat_id=101").scalar_one() == "Existing synthetic profile"
            assert connection.exec_driver_sql("SELECT payload FROM pending_reschedules WHERE chat_id=101").scalar_one() == '{"synthetic": true}'
            connection.exec_driver_sql(
                "INSERT INTO notification_outbox "
                "(key,recipient_id,recipient_is_client,kind,text,status,attempts,due_at,created_at,updated_at) "
                "VALUES ('booking:downgrade',101,1,'booking','Pending','pending',0,2000000000,2000000000,2000000000)"
            )
            before = connection.exec_driver_sql("SELECT * FROM notification_outbox").all()
        with db.engine.connect() as connection:
            with pytest.raises(RuntimeError, match="Finish pending notifications"):
                command.downgrade(_make_config(connection), "0005_pending_reschedules")
        assert current_revision(db.engine) == "0006_notification_outbox"
        with db.engine.begin() as connection:
            assert connection.exec_driver_sql("SELECT * FROM notification_outbox").all() == before
            # Reproduce acknowledgement on the historical table: only a
            # pending notification transitions to sent, before dropping it.
            result = connection.exec_driver_sql(
                "UPDATE notification_outbox SET status='sent',updated_at=2000000001,error_category=NULL "
                "WHERE key='booking:downgrade' AND status='pending'"
            )
            assert result.rowcount == 1
        with db.engine.connect() as connection:
            command.downgrade(_make_config(connection), "0005_pending_reschedules")
        assert current_revision(db.engine) == "0005_pending_reschedules"
        with db.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT name FROM clients WHERE chat_id=101").scalar_one() == "Existing synthetic profile"
            assert connection.exec_driver_sql("SELECT payload FROM pending_reschedules WHERE chat_id=101").scalar_one() == '{"synthetic": true}'
    finally:
        db.engine.dispose()
