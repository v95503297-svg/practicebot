"""Offline, read-only audience selection and bounded explicit-recipient broadcasts."""

import asyncio
import datetime as dt
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import NetworkError, RetryAfter

from appointment_bot import broadcast_audience as audience
from appointment_bot.broadcast_models import (
    BROADCAST_CANCELLED, BROADCAST_COMPLETED, RECIPIENT_SENT, BroadcastNotFoundError,
)
from appointment_bot.broadcast_repository import BroadcastRepository
from appointment_bot.broadcast_service import BroadcastService
from appointment_bot.config import settings
from appointment_bot.database_models import BlockedUser, Broadcast, BroadcastRecipient, Client
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.repositories import ClientRepository, DatabaseOperationError
from scenario_support import _clone_scenario_database


ADMIN = 1001
DAY = dt.date(2035, 1, 10)


def meeting(event_id="synthetic-event", *, owner="101", start="2035-01-10T12:00:00+03:00"):
    return {
        "id": event_id, "status": "confirmed", "summary": "Клиент записан (Synthetic client)",
        "start": {"dateTime": start},
        "end": {"dateTime": (dt.datetime.fromisoformat(start) + dt.timedelta(hours=1)).isoformat()},
        "extendedProperties": {"private": {"telegram_chat_id": owner}},
    }


@pytest.fixture
def scenario(tmp_path, migrated_scenario_template, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN])
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "audience.sqlite3")
    with db.get_session() as session:
        session.add_all([
            Client(chat_id=value, name=f"Synthetic client {value}",
                   telegram_contact=f"@synthetic_{value}", reminder_hours=3)
            for value in (101, 202, 303)
        ])
        session.add(BlockedUser(chat_id=303, blocked_by=ADMIN))
        session.commit()
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(audience.calendar, "list_events", read)
    writes = []
    for method in ("create_event", "update_event", "delete_event"):
        mocked = AsyncMock(side_effect=AssertionError("Audience must never mutate Calendar"))
        monkeypatch.setattr(audience.calendar, method, mocked)
        writes.append(mocked)
    yield SimpleNamespace(db=db, read=read, service=audience.BroadcastAudienceService(db))
    for mocked in writes:
        mocked.assert_not_awaited()
    db.engine.dispose()


@contextmanager
def queries(db):
    captured = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        # Test evidence deliberately excludes profile values and other SQL binds.
        captured.append((statement, len(parameters)))

    sql_event.listen(db.engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        sql_event.remove(db.engine, "before_cursor_execute", capture)


@pytest.mark.asyncio
async def test_preview_reads_one_bounded_calendar_range_and_one_profile_query(scenario):
    s = scenario
    s.read.return_value = [meeting(owner="202"), meeting("second", owner="101"),
                          meeting("third", owner="202"), meeting("blocked", owner="303"),
                          meeting("missing", owner="404")]
    original = deepcopy(s.read.return_value)
    with queries(s.db) as statements:
        snapshot = await s.service.preview(ADMIN, DAY, DAY)
    assert snapshot.recipient_ids == (101, 202)
    assert snapshot.from_on == snapshot.through_on == DAY
    assert snapshot.recipients[0] == audience.BroadcastAudienceRecipient(101, "Synthetic client 101", "@synthetic_101", 3)
    assert len(statements) == 1 and statements[0][0].lstrip().startswith("SELECT")
    assert "blocked_users" in statements[0][0] and statements[0][1] == 4
    s.read.assert_awaited_once()
    params = s.read.await_args.args[0]
    assert params == {
        "timeMin": "2035-01-10T00:00:00+03:00", "timeMax": "2035-01-11T00:00:00+03:00",
        "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
        "fields": "nextPageToken,items(id,status,summary,start,end,extendedProperties)",
    }
    assert s.read.return_value == original
    with pytest.raises(FrozenInstanceError):
        snapshot.recipients[0].name = "changed"
    with pytest.raises(FrozenInstanceError):
        snapshot.through_on = DAY + dt.timedelta(days=1)


@pytest.mark.asyncio
async def test_period_is_inclusive_and_uses_moscow_start_not_overlap(scenario):
    scenario.read.return_value = [
        meeting("before", owner="101", start="2035-01-09T20:59:59+00:00"),
        meeting("first", owner="202", start="2035-01-09T21:00:00+00:00"),
        meeting("last", owner="202", start="2035-02-09T20:59:59+00:00"),
        meeting("after", owner="101", start="2035-02-09T21:00:00+00:00"),
    ]
    snapshot = await scenario.service.preview(ADMIN, DAY, dt.date(2035, 2, 9))
    assert snapshot.recipient_ids == (202,)
    assert scenario.read.await_args.args[0]["timeMax"] == "2035-02-10T00:00:00+03:00"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"summary": "Alter: Synthetic client 101"}, {"summary": "Свободное окно"},
    {"summary": None}, {"status": "cancelled"}, {"id": ""}, {"id": None},
    {"start": {"date": "2035-01-10"}}, {"end": {"dateTime": "2035-01-10T11:00:00+03:00"}},
    {"start": None}, {"end": "bad"}, {"extendedProperties": None},
    {"extendedProperties": {"private": []}}, {"extendedProperties": {"private": {}}},
])
async def test_foreign_cancelled_and_malformed_events_never_establish_recipients(scenario, change):
    scenario.read.return_value = [{**meeting(), **change}, None, "not an event"]
    with queries(scenario.db) as statements:
        assert (await scenario.service.preview(ADMIN, DAY, DAY)).recipient_ids == ()
    assert statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, True, 101, "0101", "+101", " 101", "-101", "0", "١٠١", str(2**63), "101extra"])
async def test_only_explicit_canonical_positive_owner_is_used(scenario, owner):
    scenario.read.return_value = [meeting(owner=owner)]
    assert (await scenario.service.preview(ADMIN, DAY, DAY)).recipient_ids == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["owner", "cancelled", "interval"])
async def test_conflicting_duplicate_event_ids_fail_closed_in_either_order(scenario, conflict):
    original = meeting()
    other = meeting(owner="202") if conflict == "owner" else (
        {**original, "status": "cancelled"} if conflict == "cancelled" else
        meeting(start="2035-01-11T12:00:00+03:00")
    )
    for events in ([original, other, original], [other, original, other]):
        scenario.read.return_value = events
        assert (await scenario.service.preview(ADMIN, DAY, DAY)).recipient_ids == ()
    scenario.read.return_value = [original, deepcopy(original)]
    assert (await scenario.service.preview(ADMIN, DAY, DAY)).recipient_ids == (101,)


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [0, -1, True, "1001", 9999, 2**63])
async def test_authorization_precedes_calendar_and_database(scenario, admin):
    db = Mock()
    with pytest.raises(audience.BroadcastAudienceRejected):
        await audience.BroadcastAudienceService(db).preview(admin, DAY, DAY)
    db.get_session.assert_not_called()
    scenario.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_revoked_during_calendar_read_cannot_read_profiles(scenario, monkeypatch):
    async def revoke(*args, **kwargs):
        monkeypatch.setattr(settings, "ADMIN_IDS", [])
        return [meeting()]
    scenario.read.side_effect = revoke
    db = Mock()
    with pytest.raises(audience.BroadcastAudienceRejected):
        await audience.BroadcastAudienceService(db).preview(ADMIN, DAY, DAY)
    db.get_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("first,last", [
    ("2035-01-10", DAY), (DAY, "2035-01-10"), (dt.datetime(2035, 1, 10), DAY),
    (DAY, None), (DAY, DAY - dt.timedelta(days=1)), (DAY, DAY + dt.timedelta(days=31)),
    (dt.date.max, dt.date.max),
])
async def test_invalid_ranges_are_rejected_before_io(scenario, first, last):
    db = Mock()
    with pytest.raises(audience.BroadcastAudienceRejected):
        await audience.BroadcastAudienceService(db).preview(ADMIN, first, last)
    db.get_session.assert_not_called()
    scenario.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_is_fresh_and_reads_profiles_after_calendar_await(scenario):
    scenario.read.return_value = [meeting(), meeting("second", owner="202")]
    before = await scenario.service.preview(ADMIN, DAY, DAY)
    async def change_profiles(*args, **kwargs):
        with scenario.db.get_session() as session:
            profile = session.get(Client, 101)
            profile.name, profile.telegram_contact, profile.reminder_hours = "Renamed synthetic", None, 0
            session.add(BlockedUser(chat_id=202, blocked_by=ADMIN))
            session.commit()
        return [meeting(), meeting("second", owner="202")]
    scenario.read.side_effect = change_profiles
    after = await scenario.service.preview(ADMIN, DAY, DAY)
    assert before != after and after.recipient_ids == (101,)
    assert after.recipients[0] == audience.BroadcastAudienceRecipient(101, "Renamed synthetic", None, 0)
    assert before.recipients[0].name == "Synthetic client 101"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["calendar", "payload", "database"])
async def test_read_errors_are_sanitized_and_never_mean_empty(scenario, failure, caplog):
    secret = "SYNTHETIC_PRIVATE_DATA_DO_NOT_LOG"
    scenario.read.return_value = [meeting()]
    service = scenario.service
    if failure == "calendar":
        scenario.read.side_effect = CalendarServiceError(secret)
    elif failure == "payload":
        scenario.read.return_value = {"unexpected": secret}
    else:
        db = Mock()
        db.get_session.side_effect = SQLAlchemyError(secret)
        service = audience.BroadcastAudienceService(db)
    with pytest.raises(audience.BroadcastAudienceError) as caught:
        await service.preview(ADMIN, DAY, DAY)
    assert secret not in str(caught.value) and secret not in caplog.text
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None or caught.value.__suppress_context__


@pytest.mark.asyncio
async def test_large_audience_uses_bounded_projection_batches(scenario):
    ids = range(10000, 10805)
    with scenario.db.get_session() as session:
        session.add_all(Client(chat_id=value, name=f"Synthetic {value}") for value in ids)
        session.commit()
    scenario.read.return_value = [meeting(str(value), owner=str(value)) for value in reversed(ids)]
    with queries(scenario.db) as statements:
        snapshot = await scenario.service.preview(ADMIN, DAY, DAY)
    assert snapshot.recipient_ids == tuple(ids)
    assert len(statements) == 3 and all(count <= 400 for _, count in statements)
    assert all(statement.lstrip().startswith("SELECT") for statement, _ in statements)
    scenario.read.assert_awaited_once()


def test_explicit_broadcast_deduplicates_and_rechecks_profiles_and_blocks(scenario):
    service = BroadcastService(scenario.db)
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[202, 303, 404, 101, 202])
    with scenario.db.get_session() as session:
        rows = session.query(BroadcastRecipient.chat_id).filter_by(broadcast_id=progress.id).order_by(BroadcastRecipient.chat_id).all()
    assert rows == [(101,), (202,)]


@pytest.mark.parametrize("ids", [[], iter(()), [303, 404]])
def test_empty_explicit_broadcast_never_falls_back_to_all_clients(scenario, ids):
    service = BroadcastService(scenario.db)
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=ids)
    assert progress.status == BROADCAST_COMPLETED and progress.pending_count == 0
    with scenario.db.get_session() as session:
        assert session.query(BroadcastRecipient).filter_by(broadcast_id=progress.id).count() == 0
        assert session.query(Client).count() == 3


@pytest.mark.parametrize("admin,ids", [(9999, [101]), (True, [101]), (ADMIN, [True]),
                                      (ADMIN, ["101"]), (ADMIN, [0]), (ADMIN, [2**63]), (ADMIN, 101)])
def test_explicit_broadcast_rejects_invalid_identity_before_database(admin, ids):
    db = Mock()
    with pytest.raises(audience.BroadcastAudienceRejected):
        BroadcastService(db).create(admin, "Synthetic notice", recipient_ids=ids)
    db.get_session.assert_not_called()


@pytest.mark.asyncio
async def test_create_cannot_restore_deleted_or_blocked_preview_recipient(scenario):
    scenario.read.return_value = [meeting(), meeting("other", owner="202")]
    snapshot = await scenario.service.preview(ADMIN, DAY, DAY)
    with scenario.db.get_session() as session:
        session.delete(session.get(Client, 101))
        session.add(BlockedUser(chat_id=202, blocked_by=ADMIN))
        session.commit()
    progress = BroadcastService(scenario.db).create(ADMIN, "Synthetic notice", recipient_ids=snapshot.recipient_ids)
    assert progress.status == BROADCAST_COMPLETED
    with scenario.db.get_session() as session:
        assert session.query(BroadcastRecipient).count() == 0
        assert session.query(Broadcast).count() == 1


def test_omitted_selection_preserves_existing_all_unblocked_contract(scenario):
    progress = BroadcastService(scenario.db).create(999, "Legacy synthetic notice")
    with scenario.db.get_session() as session:
        rows = session.query(BroadcastRecipient.chat_id).filter_by(broadcast_id=progress.id).order_by(BroadcastRecipient.chat_id).all()
    assert rows == [(101,), (202,)]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["delete", "delete_recreate", "block"])
async def test_delivery_rechecks_recipient_after_queue_creation(scenario, change):
    service = BroadcastService(scenario.db, delay_seconds=0)
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101])
    with scenario.db.get_session() as session:
        if change.startswith("delete"):
            assert ClientRepository(session).delete_all_user_data(101)
            if change == "delete_recreate":
                session.add(Client(chat_id=101, name="Registered again"))
                session.commit()
        else:
            session.add(BlockedUser(chat_id=101, blocked_by=ADMIN))
            session.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    await service.run(progress.id, bot)
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [ADMIN]
    with scenario.db.get_session() as session:
        recipient = session.get(BroadcastRecipient, (progress.id, 101))
        if change.startswith("delete"):
            assert recipient is None, "Do not retain delivery metadata for a deleted profile"
        else:
            assert (recipient.status, recipient.attempts, recipient.last_error) == ("failed", 0, "recipient_unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RetryAfter(1), NetworkError("synthetic retry")])
@pytest.mark.parametrize("change", ["delete", "delete_recreate", "block", "cancel"])
async def test_retry_rechecks_profile_block_and_cancellation_after_sleep(scenario, mocker, error, change):
    service = BroadcastService(scenario.db, delay_seconds=0)
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101])

    async def send_message(*, chat_id, text):
        if chat_id == 101:
            raise error

    async def change_during_pause(_):
        if change == "cancel":
            service.cancel(progress.id)
        else:
            with scenario.db.get_session() as session:
                if change.startswith("delete"):
                    assert ClientRepository(session).delete_all_user_data(101)
                    if change == "delete_recreate":
                        session.add(Client(chat_id=101, name="Registered again"))
                        session.commit()
                else:
                    session.add(BlockedUser(chat_id=101, blocked_by=ADMIN))
                    session.commit()

    sleep = mocker.patch("appointment_bot.broadcast_delivery.asyncio.sleep", new_callable=AsyncMock,
                         side_effect=change_during_pause)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))
    await service.run(progress.id, bot)
    sleep.assert_awaited_once()
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [101, ADMIN]
    with scenario.db.get_session() as session:
        recipient = session.get(BroadcastRecipient, (progress.id, 101))
        if change.startswith("delete"):
            assert recipient is None, "A retry must not recreate removed recipient metadata"
        else:
            assert (recipient.status, recipient.attempts, recipient.last_error) == ("failed", 1, "recipient_unavailable")
    assert service.get_progress(progress.id).status == (BROADCAST_CANCELLED if change == "cancel" else BROADCAST_COMPLETED)


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted_id", [101, 202], ids=["inflight_recipient", "next_snapshot_recipient"])
@pytest.mark.parametrize("recreate", [False, True], ids=["delete", "delete_then_register"])
async def test_deletion_during_send_does_not_recreate_metadata_or_reuse_old_audience(scenario, deleted_id, recreate):
    service = BroadcastService(scenario.db, delay_seconds=0)
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101, 202])
    reached, release = asyncio.Event(), asyncio.Event()

    async def send_message(*, chat_id, text):
        if chat_id == 101:
            reached.set()
            await release.wait()

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message))
    task = asyncio.create_task(service.run(progress.id, bot))
    try:
        await asyncio.wait_for(reached.wait(), 3)
        with scenario.db.get_session() as session:
            assert ClientRepository(session).delete_all_user_data(deleted_id)
            if recreate:
                session.add(Client(chat_id=deleted_id, name="Registered again"))
                session.commit()
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    # An already dispatched request cannot be recalled; later dispatches must
    # honor privacy deletion, including after the same Telegram ID registers.
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == (
        [101, 202, ADMIN] if deleted_id == 101 else [101, ADMIN])
    with scenario.db.get_session() as session:
        assert session.get(BroadcastRecipient, (progress.id, deleted_id)) is None
        remaining = session.get(BroadcastRecipient, (progress.id, 202 if deleted_id == 101 else 101))
        assert remaining.status == RECIPIENT_SENT
    result = service.get_progress(progress.id)
    assert result.status == BROADCAST_COMPLETED
    assert (result.total_count, result.sent_count, result.failed_count, result.pending_count) == (1, 1, 0, 0)
    bot.send_message.reset_mock()
    await service.run(progress.id, bot)
    bot.send_message.assert_not_awaited()


def test_marking_removed_recipient_is_noop_but_missing_broadcast_remains_error(scenario):
    service = BroadcastService(scenario.db, delay_seconds=0)
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101])
    with scenario.db.get_session() as session:
        assert ClientRepository(session).delete_all_user_data(101)
        repository = BroadcastRepository(session)
        assert repository.mark_recipient(progress.id, 101, RECIPIENT_SENT, 1) is False
        assert session.get(BroadcastRecipient, (progress.id, 101)) is None
        with pytest.raises(BroadcastNotFoundError):
            repository.mark_recipient(progress.id + 1, 101, RECIPIENT_SENT, 1)


@pytest.mark.asyncio
async def test_recipient_persistence_failure_still_stops_broadcast_without_hiding_storage_error(scenario, caplog):
    now = [100.0]
    service = BroadcastService(scenario.db, delay_seconds=0, clock=lambda: now[0])
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101, 202])
    bot = SimpleNamespace(send_message=AsyncMock())
    secret = "SYNTHETIC_PRIVATE_PERSISTENCE_ERROR_DO_NOT_LOG"

    def unavailable(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("UPDATE BROADCAST_RECIPIENTS"):
            raise SQLAlchemyError(secret)

    sql_event.listen(scenario.db.engine, "before_cursor_execute", unavailable)
    try:
        assert await service.run(progress.id, bot) is False
    finally:
        sql_event.remove(scenario.db.engine, "before_cursor_execute", unavailable)
    assert not service.is_running
    pending = service.get_progress(progress.id)
    assert (pending.status, pending.pending_count, pending.sent_count) == ("running", 2, 0)
    warnings = [record for record in caplog.records if record.name == "appointment_bot.broadcast_service"]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == f"broadcast_deferred id={progress.id} error_type=DatabaseOperationError"
    assert warnings[0].exc_info is None and secret not in caplog.text
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [101]
    with scenario.db.get_session() as session:
        for chat_id in (101, 202):
            recipient = session.get(BroadcastRecipient, (progress.id, chat_id))
            assert (recipient.status, recipient.attempts, recipient.last_error) == ("pending", 0, None)

    # Storage is restored, but the live worker still observes its backoff.
    now[0] += 29
    assert await service.recover_pending(bot) == 0
    assert bot.send_message.await_count == 1
    now[0] += 1
    assert await service.recover_pending(bot) == 1
    result = service.get_progress(progress.id)
    assert (result.status, result.sent_count, result.pending_count) == (BROADCAST_COMPLETED, 2, 0)
    # The accepted send to 101 is acknowledged, not delivered a second time.
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [101, 202, ADMIN]
    assert await service.recover_pending(bot) == 0
    assert bot.send_message.await_count == 3


@pytest.mark.asyncio
async def test_cancelled_delivery_task_does_not_mark_recipient_or_swallow_cancellation(scenario):
    service = BroadcastService(scenario.db, delay_seconds=0)
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101])
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await service.run(progress.id, bot)
    assert not service.is_running
    with scenario.db.get_session() as session:
        recipient = session.get(BroadcastRecipient, (progress.id, 101))
        assert (recipient.status, recipient.attempts, recipient.last_error) == ("pending", 0, None)


@pytest.mark.asyncio
async def test_guard_database_error_stops_send_and_preserves_recoverable_queue(scenario, caplog):
    now = [100.0]
    service = BroadcastService(scenario.db, delay_seconds=0, clock=lambda: now[0])
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101])
    bot = SimpleNamespace(send_message=AsyncMock())
    secret = "SYNTHETIC_PRIVATE_ERROR_DO_NOT_LOG"

    def unavailable(connection, cursor, statement, parameters, context, executemany):
        if "FROM clients" in statement:
            raise SQLAlchemyError(secret)

    sql_event.listen(scenario.db.engine, "before_cursor_execute", unavailable)
    try:
        assert await service.run(progress.id, bot) is False
    finally:
        sql_event.remove(scenario.db.engine, "before_cursor_execute", unavailable)
    warnings = [record for record in caplog.records if record.name == "appointment_bot.broadcast_service"]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == f"broadcast_deferred id={progress.id} error_type=DatabaseOperationError"
    assert warnings[0].exc_info is None and secret not in caplog.text
    bot.send_message.assert_not_awaited()
    assert not service.is_running
    pending = service.get_progress(progress.id)
    assert (pending.status, pending.pending_count, pending.sent_count) == ("running", 1, 0)
    with scenario.db.get_session() as session:
        recipient = session.get(BroadcastRecipient, (progress.id, 101))
        assert (recipient.status, recipient.attempts, recipient.last_error) == ("pending", 0, None)

    now[0] += 29
    assert await service.recover_pending(bot) == 0
    bot.send_message.assert_not_awaited()
    now[0] += 1
    assert await service.recover_pending(bot) == 1
    result = service.get_progress(progress.id)
    assert (result.status, result.sent_count, result.pending_count) == (BROADCAST_COMPLETED, 1, 0)
    assert [call.kwargs["chat_id"] for call in bot.send_message.await_args_list] == [101, ADMIN]
    assert await service.recover_pending(bot) == 0
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_custom_delivery_keeps_three_argument_contract_and_initial_guard(scenario, blocked):
    calls = []

    class LegacyDelivery:
        async def deliver(self, bot, chat_id, message_text):
            calls.append((bot, chat_id, message_text))
            return RECIPIENT_SENT, 1, None

        async def send_report(self, bot, admin_chat_id, text, broadcast_id):
            pass

    service = BroadcastService(scenario.db, delay_seconds=0, delivery=LegacyDelivery())
    progress = service.create(ADMIN, "Synthetic notice", recipient_ids=[101])
    if blocked:
        with scenario.db.get_session() as session:
            session.add(BlockedUser(chat_id=101, blocked_by=ADMIN))
            session.commit()
    bot = object()
    await service.run(progress.id, bot)
    assert calls == ([] if blocked else [(bot, 101, "Synthetic notice")])
    result = service.get_progress(progress.id)
    assert (result.sent_count, result.failed_count) == ((0, 1) if blocked else (1, 0))
