"""Synthetic durable history: stable identities, bounded imports and private reads."""

import copy
import datetime as dt
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event as sa_event

from appointment_bot import meeting_history as history
from appointment_bot.database import Database
from appointment_bot.database_models import (
    AppointmentActivity, Client, MeetingHistoryChange, MeetingHistoryProfile, MeetingRecord,
    PendingRecurringOperation, PendingReschedule, SessionAttendance,
)
from appointment_bot.config import settings

NOW = dt.datetime(2026, 9, 25, 12, tzinfo=dt.timezone.utc)


@pytest.fixture
def db(tmp_path):
    database = Database(f"sqlite:///{(tmp_path / 'history.db').as_posix()}")
    database.migrate()
    with database.get_session() as session, session.begin():
        session.add_all([Client(chat_id=101, name="Synthetic"), Client(chat_id=202, name="Synthetic other")])
    yield database
    database.engine.dispose()


def event(event_id="synthetic", day=20, owner=101, *, recurring=False):
    return {"id": event_id, "etag": '"synthetic-etag"', "summary": "Клиент записан (Synthetic)",
            "start": {"dateTime": f"2026-09-{day:02}T10:00:00+00:00"},
            "end": {"dateTime": f"2026-09-{day:02}T10:55:00+00:00"},
            "extendedProperties": {"private": {"telegram_chat_id": str(owner),
                                                   "booking_origin": "recurring" if recurring else "manual"}}}


def booked(db, op="book", value=None):
    value = value or event()
    history.prepare(db, op, int(value["extendedProperties"]["private"]["telegram_chat_id"]), "booked", after=value)
    history.finish(db, op)
    return value


def allow_legacy(db):
    with db.get_session() as session, session.begin():
        history.ensure_profile(session, 101, now=NOW, legacy_import_allowed=True)


def test_stable_meeting_through_multiple_transfers_and_cancel(db):
    first = booked(db, value=event(recurring=True))
    meeting_id = history.list_meetings(db, 101, now=NOW).items[0].meeting_id
    second, third = event("second", 21), event("third", 22)
    for op, before, after in (("z_move1", first, second), ("a_move2", second, third)):
        history.prepare(db, op, 101, "rescheduled", before=before, after=after)
        history.finish(db, op)
    history.prepare(db, "cancel", 101, "cancelled", before=third, reason="Отпуск")
    history.finish(db, "cancel")
    page = history.list_meetings(db, 101, now=NOW)
    assert len(page.items) == 1
    item = page.items[0]
    assert (item.meeting_id, item.event_id, item.status, item.recurring, item.moved, item.reason) == (
        meeting_id, "third", "cancelled", True, True, "Отпуск")
    assert [change.action for change in history.detail(db, 101, meeting_id, now=NOW).changes] == [
        "booked", "rescheduled", "rescheduled", "cancelled"]
    assert [change.new_start.day if change.new_start else None
            for change in history.detail(db, 101, meeting_id, now=NOW).changes] == [20, 21, 22, None]


def test_same_slot_rebooked_same_client_is_separate_meeting(db):
    value = booked(db)
    history.prepare(db, "cancel", 101, "cancelled", before=value)
    history.finish(db, "cancel")
    booked(db, "newbook", value)
    page = history.list_meetings(db, 101, now=NOW)
    assert len(page.items) == 2
    assert {item.status for item in page.items} == {"cancelled", "past"}
    assert len({item.meeting_id for item in page.items}) == 2


def test_operation_retry_does_not_duplicate_and_conflict_does_not_overwrite(db):
    value = booked(db)
    history.prepare(db, "book", 101, "booked", after=value)
    assert history.finish(db, "book") == history.finish(db, "book")
    with pytest.raises(history.HistoryConflict):
        history.prepare(db, "book", 202, "booked", after=event(owner=202))
    assert len(history.list_meetings(db, 101, now=NOW).items) == 1
    assert not history.list_meetings(db, 202, now=NOW).items


def test_pending_book_hidden_and_pending_cancel_uncertain_until_finish(db):
    value = event()
    history.prepare(db, "book", 101, "booked", after=value)
    assert not history.list_meetings(db, 101, now=NOW).items
    history.finish(db, "book")
    history.prepare(db, "cancel", 101, "cancelled", before=value)
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "uncertain"
    history.abort(db, "cancel")
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "past"


def test_previous_marker_resolved_before_following_cancel(db):
    value = event()
    value["extendedProperties"]["private"][history.MARKER] = "book"
    history.prepare(db, "book", 101, "booked", after=value)
    history.prepare(db, "cancel", 101, "cancelled", before=value)
    history.finish(db, "cancel")
    with db.get_session() as session:
        assert session.query(MeetingRecord).count() == 1
        assert session.get(MeetingHistoryChange, "book").phase == "applied"


@pytest.mark.parametrize("tamper", ["owner", "start", "marker"])
def test_recovery_requires_exact_operation_owner_and_interval(db, tamper):
    value = event()
    value["extendedProperties"]["private"][history.MARKER] = "book"
    history.prepare(db, "book", 101, "booked", after=value)
    if tamper == "owner":
        value["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif tamper == "start":
        value["start"]["dateTime"] = "2026-09-20T10:01:00+00:00"
    else:
        value["extendedProperties"]["private"][history.MARKER] = "foreign"
    assert not history.reconcile_event(db, 101, value)
    with db.get_session() as session:
        assert session.get(MeetingHistoryChange, "book").phase == "pending"


def test_cancellation_recovery_requires_freed_slot_not_foreign_booked(db):
    value = booked(db)
    history.prepare(db, "cancel", 101, "cancelled", before=value)
    freed = copy.deepcopy(value)
    freed["extendedProperties"]["private"] = {history.MARKER: "cancel", "telegram_chat_id": "202"}
    assert not history.reconcile_event(db, 101, freed)
    del freed["extendedProperties"]["private"]["telegram_chat_id"]
    assert history.reconcile_event(db, 101, freed)
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "cancelled"


def test_foreign_meeting_details_never_disclosed(db):
    booked(db)
    meeting = history.list_meetings(db, 101, now=NOW).items[0]
    assert history.detail(db, 202, meeting.meeting_id, now=NOW) is None
    assert history.detail_for_event(db, 202, event(), now=NOW) is None
    with pytest.raises(history.HistoryUnavailable):
        history.list_meetings(db, 303, now=NOW)


def test_fresh_exact_attendance_and_cancelled_not_no_show(db):
    value = booked(db)
    snap = history._snapshot(value, 101)
    with db.get_session() as session, session.begin():
        session.add(SessionAttendance(calendar_key=settings.CALENDAR_ID, event_id=value["id"], chat_id=101,
                                      start_iso=snap["start"], end_iso=snap["end"], identity=snap["identity"],
                                      no_show=1, version="a" * 32, marked_by=1001, marked_at=1))
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "no_show"
    with db.get_session() as session, session.begin():
        session.get(SessionAttendance, (settings.CALENDAR_ID, value["id"])).identity = "b" * 64
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "past"
    assert not history.list_meetings(db, 101, now=NOW, exceptions_only=True).items


def test_pagination_period_future_cancellation_and_no_calendar_on_reads(db, monkeypatch):
    calendar = AsyncMock(side_effect=AssertionError("Local pagination must not query Calendar"))
    monkeypatch.setattr(history.calendar, "list_events", calendar)
    for day in range(10, 18):
        booked(db, f"book{day}", event(str(day), day))
    future = booked(db, "future", event("future", 30))
    history.prepare(db, "cancel", 101, "cancelled", before=future)
    history.finish(db, "cancel")
    first = history.list_meetings(db, 101, now=NOW)
    second = history.list_meetings(db, 101, now=NOW, offset=5)
    assert len(first.items) == 5 and first.has_more
    assert len(second.items) == 4 and not second.has_more
    assert not ({item.meeting_id for item in first.items} & {item.meeting_id for item in second.items})
    assert first.first_date == dt.date(2026, 9, 10)
    assert first.last_date == dt.date(2026, 9, 30)
    assert len(history.list_meetings(db, 101, now=NOW, start_date=dt.date(2026, 9, 12), end_date=dt.date(2026, 9, 13)).items) == 2
    calendar.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_import_idempotent_and_missing_is_uncertain_not_cancelled(db, monkeypatch):
    allow_legacy(db)
    calendar = AsyncMock(return_value=[event()])
    monkeypatch.setattr(history.calendar, "list_events", calendar)
    assert (await history.refresh(db, 101, NOW)).imported == 1
    assert (await history.refresh(db, 101, NOW)).imported == 0
    calendar.return_value = []
    await history.refresh(db, 101, NOW)
    item = history.list_meetings(db, 101, now=NOW).items[0]
    assert item.status == "uncertain" and item.reason is None


@pytest.mark.asyncio
async def test_refresh_native_booking_on_slot_created_before_profile_is_kept(db, monkeypatch):
    value = booked(db)
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[value]))
    result = await history.refresh(db, 101, NOW)
    assert result.skipped == 0 and result.imported == 0
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "past"


@pytest.mark.asyncio
async def test_unknown_old_calendar_does_not_resurrect_after_profile_recreation(db, monkeypatch):
    value = event()
    value["created"] = "2020-01-01T00:00:00Z"
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[value]))
    await history.refresh(db, 101, NOW)
    assert not history.list_meetings(db, 101, now=NOW).items


@pytest.mark.asyncio
async def test_refresh_legacy_cancel_without_invented_duration_actor_or_reason(db, monkeypatch):
    allow_legacy(db)
    with db.get_session() as session, session.begin():
        session.add(AppointmentActivity(key="legacycancel", chat_id=101, action="cancelled", event_id="old",
                                         old_start="2026-09-01T10:00:00+00:00", new_start=None, created_at=1))
        session.add(AppointmentActivity(key="legacymove", chat_id=101, action="rescheduled", event_id="unknown",
                                         old_start="2026-09-02T10:00:00+00:00", new_start="2026-09-03T10:00:00+00:00", created_at=2))
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[]))
    result = await history.refresh(db, 101, NOW)
    assert result.incomplete
    item = history.list_meetings(db, 101, now=NOW).items[0]
    assert item.status == "cancelled" and item.end is None and item.actor == "unknown" and item.reason is None
    assert (await history.refresh(db, 101, NOW)).imported == 0


@pytest.mark.asyncio
async def test_conflicting_calendar_pages_fail_without_state_change(db, monkeypatch):
    value = booked(db)
    changed = copy.deepcopy(value)
    changed["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[value, changed]))
    with pytest.raises(history.HistoryUnavailable):
        await history.refresh(db, 101, NOW)
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "past"


@pytest.mark.asyncio
async def test_delete_recreate_during_calendar_read_rejected(db, monkeypatch):
    allow_legacy(db)
    async def changed(*args, **kwargs):
        with db.get_session() as session, session.begin():
            session.query(MeetingHistoryProfile).filter_by(chat_id=101).delete()
            history.ensure_profile(session, 101, now=NOW)
        return [event()]
    monkeypatch.setattr(history.calendar, "list_events", changed)
    with pytest.raises(history.HistoryUnavailable, match="Профиль изменился"):
        await history.refresh(db, 101, NOW)
    assert not history.list_meetings(db, 101, now=NOW).items


def test_no_raw_private_content_stored_and_reason_length_enforced(db):
    value = event()
    value.update(description="PRIVATE NOTES https://secret.invalid", location="PRIVATE ADDRESS")
    booked(db, value=value)
    with db.get_session() as session:
        payload = session.get(MeetingHistoryChange, "book").payload
        assert all(word not in payload for word in ("PRIVATE", "Synthetic", "secret.invalid", "telegram_chat_id"))
    with pytest.raises(history.HistoryConflict):
        history.prepare(db, "long", 101, "cancelled", before=value, reason="x" * 501)


@pytest.mark.asyncio
async def test_concurrent_cancellation_during_refresh_cannot_resurrect_snapshot(db, monkeypatch):
    value = booked(db)
    async def stale(*args, **kwargs):
        history.prepare(db, "cancel", 101, "cancelled", before=value)
        history.finish(db, "cancel")
        return [value]
    monkeypatch.setattr(history.calendar, "list_events", stale)
    with pytest.raises(history.HistoryUnavailable, match="Записи изменились"):
        await history.refresh(db, 101, NOW)
    page = history.list_meetings(db, 101, now=NOW)
    assert len(page.items) == 1 and page.items[0].status == "cancelled"


@pytest.mark.asyncio
async def test_owned_alter_title_is_not_imported_as_bot_meeting(db, monkeypatch):
    allow_legacy(db)
    value = event()
    value["summary"] = "Alter: Synthetic"
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[value]))
    result = await history.refresh(db, 101, NOW)
    assert result.skipped == 1 and not history.list_meetings(db, 101, now=NOW).items


@pytest.mark.parametrize("protocol", ["recurring", "replacement"])
def test_durable_cancellation_release_markers_reconcile_before_slot_reuse(db, protocol):
    value = booked(db)
    if protocol == "recurring":
        operation, private = "recurring-cancel:synthetic", {"recurring_cancel_id": "synthetic"}
    else:
        import hashlib
        operation = "replacement:synthetic:cancelled:" + hashlib.sha256(value["id"].encode()).hexdigest()
        private = {"recurring_replace_release": "synthetic"}
    history.prepare(db, operation, 101, "cancelled", before=value, reason="Synthetic reason")
    free = copy.deepcopy(value)
    free["extendedProperties"]["private"] = private
    assert history.reconcile_event(db, 101, free)
    assert history.list_meetings(db, 101, now=NOW).items[0].reason == "Synthetic reason"


def test_db_failure_is_explicit_not_empty_or_success(db):
    def fail(connection, cursor, statement, parameters, context, executemany):
        if "meeting_records" in statement:
            from sqlalchemy.exc import OperationalError
            raise OperationalError("synthetic", {}, Exception("private"))
    sa_event.listen(db.engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(history.HistoryUnavailable, match="временно недоступна"):
            history.list_meetings(db, 101, now=NOW)
    finally:
        sa_event.remove(db.engine, "before_cursor_execute", fail)


def test_pending_batch_cursor_skips_malformed_without_starvation(db):
    for day in range(10, 14):
        history.prepare(db, str(day), 101, "booked", after=event(str(day), day))
    with db.get_session() as session, session.begin():
        session.get(MeetingHistoryChange, "10").payload = "broken"
    assert history.pending_event_batch(db, limit=2) == (("10", None, 101), ("11", "11", 101))
    assert history.pending_event_batch(db, after="11", limit=2) == (("12", "12", 101), ("13", "13", 101))


def test_settle_unknown_does_not_claim_booking_or_cancel(db):
    history.prepare(db, "book", 101, "booked", after=event())
    assert history.settle_uncertain(db, "book")
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "uncertain"
    with db.get_session() as session:
        assert session.get(MeetingHistoryChange, "book").phase == "aborted"


@pytest.mark.asyncio
@pytest.mark.parametrize("journal", ["reschedule", "replacement"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_refresh_refuses_pending_durable_claim_without_creating_second_card(db, monkeypatch, journal, legacy):
    if legacy:
        allow_legacy(db)
    source = booked(db)
    target = event("target", 21)
    marker = "reschedule_id" if journal == "reschedule" else "recurring_replace_claim"
    target["extendedProperties"]["private"][marker] = "synthetic-operation"
    action = "rescheduled" if journal == "reschedule" else "booked"
    operation = "reschedule:synthetic-operation" if journal == "reschedule" else "replacement:synthetic-operation:booked"
    history.prepare(db, operation, 101, action, before=source if action == "rescheduled" else None, after=target)
    with db.get_session() as session, session.begin():
        pending = (PendingReschedule(chat_id=101, payload="{}") if journal == "reschedule"
                   else PendingRecurringOperation(chat_id=101, kind="replacement", payload="{}"))
        session.add(pending)
    listing = AsyncMock(return_value=[source, target])
    monkeypatch.setattr(history.calendar, "list_events", listing)
    with pytest.raises(history.HistoryUnavailable):
        await history.refresh(db, 101, NOW)
    listing.assert_not_awaited()
    with db.get_session() as session:
        assert session.get(MeetingHistoryChange, operation).phase == "pending"
        assert session.get(type(pending), 101) is not None
        assert session.query(MeetingRecord).filter_by(chat_id=101).count() == (1 if journal == "reschedule" else 2)
    history.finish(db, operation)
    with db.get_session() as session:
        assert session.query(MeetingRecord).filter_by(chat_id=101, event_id="target").count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("journal", ["reschedule", "replacement"])
async def test_refresh_checks_durable_journal_again_after_calendar_read(db, monkeypatch, journal):
    value = booked(db)
    async def started(*args, **kwargs):
        with db.get_session() as session, session.begin():
            session.add(PendingReschedule(chat_id=101, payload="{}") if journal == "reschedule" else
                        PendingRecurringOperation(chat_id=101, kind="replacement", payload="{}"))
        return [value, event("unconfirmed-target", 21)]
    monkeypatch.setattr(history.calendar, "list_events", started)
    with pytest.raises(history.HistoryUnavailable):
        await history.refresh(db, 101, NOW)
    assert len(history.list_meetings(db, 101, now=NOW).items) == 1
    with db.get_session() as session:
        assert session.query(MeetingRecord).filter_by(event_id="unconfirmed-target").count() == 0


def _no_show(db, value):
    snapshot = history._snapshot(value, 101)
    with db.get_session() as session, session.begin():
        session.add(SessionAttendance(calendar_key=settings.CALENDAR_ID, event_id=value["id"], chat_id=101,
                                      start_iso=snapshot["start"], end_iso=snapshot["end"], identity=snapshot["identity"],
                                      no_show=1, version="a" * 32, marked_by=1001, marked_at=1))


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", ["Alter: Synthetic", "External appointment"])
async def test_refresh_known_owned_renamed_event_invalidates_stale_no_show(db, monkeypatch, summary):
    value = booked(db)
    unrelated = booked(db, "unrelated", event("unrelated", 19))
    _no_show(db, value)
    _no_show(db, unrelated)
    renamed = copy.deepcopy(value)
    renamed["summary"] = summary
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[renamed, unrelated]))
    result = await history.refresh(db, 101, NOW)
    assert result.skipped == 1 and result.incomplete and result.imported == 0
    items = {item.event_id: item for item in history.list_meetings(db, 101, now=NOW).items}
    assert items[value["id"]].status == "uncertain" and items[value["id"]].reason is None
    assert items["unrelated"].status == "no_show"
    with db.get_session() as session:
        record = session.query(MeetingRecord).filter_by(event_id=value["id"]).one()
        assert record.identity is None
        assert session.get(SessionAttendance, (settings.CALENDAR_ID, value["id"])).no_show == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["owner", "missing_summary", "bad_summary", "empty_summary", "interval", "status"])
async def test_refresh_malformed_or_foreign_result_does_not_invalidate_known_identity(db, monkeypatch, tamper):
    value = booked(db)
    _no_show(db, value)
    changed = copy.deepcopy(value)
    changed["summary"] = "Alter: Synthetic"
    if tamper == "owner":
        changed["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    elif tamper == "missing_summary":
        del changed["summary"]
    elif tamper == "bad_summary":
        changed["summary"] = {"malformed": True}
    elif tamper == "empty_summary":
        changed["summary"] = "  "
    elif tamper == "interval":
        changed["start"] = {"dateTime": "invalid"}
    else:
        changed["status"] = "unknown"
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[changed]))
    result = await history.refresh(db, 101, NOW)
    assert result.skipped == 1 and result.incomplete
    assert history.list_meetings(db, 101, now=NOW).items[0].status == "no_show"


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [100, 1000])
@pytest.mark.parametrize("markers", [False, True])
async def test_refresh_unchanged_records_have_bounded_queries_and_no_writes(db, monkeypatch, count, markers):
    allow_legacy(db)
    values = [event(f"synthetic-{index}") for index in range(count)]
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=values))
    assert (await history.refresh(db, 101, NOW)).imported == count
    with db.get_session() as session, session.begin():
        rows = {row.event_id: row for row in session.query(MeetingRecord).all()}
        before = {row.meeting_id: row.updated_at for row in rows.values()}
        revision = session.get(MeetingHistoryProfile, 101).revision
        if markers:
            for value in values:
                operation = f"synthetic-marker-{value['id']}"
                value["extendedProperties"]["private"][history.MARKER] = operation
                session.add(MeetingHistoryChange(
                    operation_id=operation, meeting_id=rows[value["id"]].meeting_id, chat_id=101,
                    action="booked", phase="applied", actor="unknown", actor_id=None, reason=None,
                    payload=json.dumps({"calendar": settings.CALENDAR_ID, "before": None,
                                        "after": history._snapshot(value, 101)}),
                    created_at=1, confirmed_at=1, sequence=1,
                ))
    statements = []
    def captured(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().upper())
    sa_event.listen(db.engine, "before_cursor_execute", captured)
    try:
        result = await history.refresh(db, 101, NOW + dt.timedelta(seconds=60))
    finally:
        sa_event.remove(db.engine, "before_cursor_execute", captured)
    assert result.imported == result.skipped == 0
    assert len(statements) <= 16
    assert not [statement for statement in statements if statement.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
    with db.get_session() as session:
        assert {row.meeting_id: row.updated_at for row in session.query(MeetingRecord).all()} == before
        assert session.get(MeetingHistoryProfile, 101).revision == revision


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [100, 1000])
async def test_refresh_existing_legacy_cancellations_have_bounded_queries_and_no_writes(db, monkeypatch, count):
    allow_legacy(db)
    with db.get_session() as session, session.begin():
        session.add_all([AppointmentActivity(key=f"legacy-{index}", chat_id=101, action="cancelled",
                                            event_id=f"legacy-{index}", old_start="2026-09-01T10:00:00+00:00",
                                            new_start=None, created_at=1) for index in range(count)])
    monkeypatch.setattr(history.calendar, "list_events", AsyncMock(return_value=[]))
    assert (await history.refresh(db, 101, NOW)).imported == count
    statements = []
    def captured(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().upper())
    sa_event.listen(db.engine, "before_cursor_execute", captured)
    try:
        result = await history.refresh(db, 101, NOW + dt.timedelta(seconds=60))
    finally:
        sa_event.remove(db.engine, "before_cursor_execute", captured)
    assert result.imported == result.skipped == 0
    assert len(statements) <= 14
    assert not [statement for statement in statements if statement.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
