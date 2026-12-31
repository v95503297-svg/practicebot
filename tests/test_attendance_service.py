"""No-show exceptions use fresh Calendar identity and local CAS, never Calendar writes."""

from contextlib import contextmanager
import asyncio
from copy import deepcopy
from dataclasses import FrozenInstanceError
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy import event as sql_event
from sqlalchemy.exc import SQLAlchemyError

from appointment_bot import attendance
from appointment_bot.config import settings
from appointment_bot.database_models import Client, NotificationOutbox, SessionAttendance


NOW = dt.datetime(2035, 1, 10, 15, tzinfo=dt.timezone.utc)
ADMIN, OTHER = 701, 702


def calendar_event(event_id="synthetic-event", *, source="bot", offset=-2, owner="901"):
    start = NOW + dt.timedelta(hours=offset, microseconds=123456)
    return {"id": event_id, "summary": "Клиент записан (Synthetic client)" if source == "bot" else "📋 Alter: Synthetic client (login) (онлайн)",
            "status": "confirmed", "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
            "extendedProperties": {"private": {"telegram_chat_id": owner}}}


def preview(snapshot):
    return dict(expected_version=snapshot.version, expected_start=snapshot.start,
                expected_end=snapshot.end, expected_identity=snapshot.identity,
                expected_calendar_key=snapshot.calendar_key)


@pytest.fixture
def scenario(tmp_path, monkeypatch, migrated_scenario_template):
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN, OTHER])
    monkeypatch.setattr(settings, "CALENDAR_ID", "synthetic-calendar")
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "attendance.sqlite3")
    with db.get_session() as session:
        session.add(Client(chat_id=901, name="Synthetic client"))
        session.commit()
    raw = calendar_event()
    read = AsyncMock(side_effect=lambda event_id: deepcopy(raw))
    monkeypatch.setattr(attendance.calendar, "get_event", read)
    for name in ("create_event", "update_event", "delete_event"):
        monkeypatch.setattr(attendance.calendar, name, AsyncMock(side_effect=AssertionError("No Calendar writes")))
    service = attendance.AttendanceService(db, clock=lambda: NOW)
    yield SimpleNamespace(db=db, service=service, raw=raw, read=read)
    db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["bot", "alter"])
async def test_explicit_mark_is_local_immutable_and_survives_restart(scenario, source):
    s = scenario
    s.raw.update(calendar_event(source=source))
    before = await s.service.get_event(ADMIN, s.raw["id"])
    assert before.version is None and before.can_mark and not before.no_show
    assert before.start.endswith(".123456+00:00") and before.source == source
    with pytest.raises(FrozenInstanceError):
        before.name = "changed"
    with s.db.get_session() as session:
        assert session.query(SessionAttendance).count() == 0
    after = await s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    assert after.no_show and after.version and after.version != before.version
    assert s.read.await_count == 2
    restarted = attendance.AttendanceService(s.db, clock=lambda: NOW)
    assert await restarted.get_event(ADMIN, before.event_id) == after
    with s.db.get_session() as session:
        row = session.query(SessionAttendance).one()
        assert (row.calendar_key, row.event_id, row.marked_by) == (settings.CALENDAR_ID, before.event_id, ADMIN)
        assert row.chat_id == (901 if source == "bot" else None)
        assert row.no_show == 1 and row.identity == before.identity
        assert not any("Synthetic client" in str(value) for value in row.__dict__.values())
        assert session.get(Client, 901).name == "Synthetic client"
        assert session.query(NotificationOutbox).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [0, -1, True, "701", 999, 2**63])
async def test_unauthorized_cannot_read_calendar_or_database(scenario, admin):
    service = attendance.AttendanceService(Mock())
    for operation in (service.get_event(admin, "synthetic-event"), service.set_no_show(
            admin, "synthetic-event", expected_version=None, expected_start="", expected_end="",
            expected_identity="", expected_calendar_key="", no_show=True)):
        with pytest.raises(attendance.AttendanceUnavailable):
            await operation
    scenario.read.assert_not_awaited()
    service.db.get_session.assert_not_called()


@pytest.mark.asyncio
async def test_permission_is_rechecked_after_calendar_await(scenario, monkeypatch):
    async def revoke(_):
        monkeypatch.setattr(settings, "ADMIN_IDS", [OTHER])
        return deepcopy(scenario.raw)
    scenario.read.side_effect = revoke
    with pytest.raises(attendance.AttendanceUnavailable):
        await scenario.service.get_event(ADMIN, scenario.raw["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("event_id", [None, 123, "", "../secret", "event\nPRIVATE", "x" * 1025, "я"])
async def test_invalid_event_identifier_is_rejected_before_calendar_or_database(scenario, event_id):
    service = attendance.AttendanceService(Mock())
    with pytest.raises(attendance.AttendanceUnavailable) as error:
        await service.get_event(ADMIN, event_id)
    assert "PRIVATE" not in str(error.value)
    scenario.read.assert_not_awaited()
    service.db.get_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", " ", "key\nPRIVATE", "x" * 1025])
async def test_invalid_calendar_key_is_sanitized_before_network(scenario, monkeypatch, key):
    monkeypatch.setattr(settings, "CALENDAR_ID", key)
    with pytest.raises(attendance.AttendanceUnavailable) as error:
        await scenario.service.get_event(ADMIN, scenario.raw["id"])
    assert "PRIVATE" not in str(error.value)
    scenario.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_calendar_switch_during_read_does_not_mix_namespaces(scenario, monkeypatch):
    async def change_calendar(_):
        monkeypatch.setattr(settings, "CALENDAR_ID", "changed-calendar")
        return deepcopy(scenario.raw)
    scenario.read.side_effect = change_calendar
    with pytest.raises(attendance.AttendanceConflict):
        await scenario.service.get_event(ADMIN, scenario.raw["id"])


@pytest.mark.asyncio
async def test_calendar_transport_error_is_sanitized_not_a_missing_event(scenario):
    scenario.read.side_effect = attendance.CalendarServiceError("PRIVATE_TRANSPORT_BODY")
    with pytest.raises(attendance.AttendanceError) as error:
        await scenario.service.get_event(ADMIN, scenario.raw["id"])
    assert "PRIVATE" not in str(error.value) and "Календарь временно недоступен" in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "cancelled", "personal", "all-day", "reversed", "mismatched-id"])
async def test_missing_or_unrecognized_calendar_event_cannot_be_marked(scenario, change):
    before = await scenario.service.get_event(ADMIN, scenario.raw["id"])
    if change == "deleted":
        scenario.read.side_effect = lambda _: None
    elif change == "cancelled":
        scenario.raw["status"] = "cancelled"
    elif change == "personal":
        scenario.raw["summary"] = "Personal event"
    elif change == "all-day":
        scenario.raw["start"] = {"date": "2035-01-10"}
    elif change == "reversed":
        scenario.raw["end"] = scenario.raw["start"]
    else:
        scenario.raw["id"] = "another-instance"
    with pytest.raises(attendance.AttendanceUnavailable):
        await scenario.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    with scenario.db.get_session() as session:
        assert session.query(SessionAttendance).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [-0.5, 1])
async def test_ongoing_and_future_can_be_viewed_but_not_marked(scenario, offset):
    scenario.raw.update(calendar_event(offset=offset))
    item = await scenario.service.get_event(ADMIN, scenario.raw["id"])
    assert not item.can_mark and not item.no_show
    with pytest.raises(attendance.AttendanceUnavailable, match="после окончания"):
        await scenario.service.set_no_show(ADMIN, item.event_id, no_show=True, **preview(item))


@pytest.mark.asyncio
async def test_exact_end_boundary_is_markable(scenario):
    scenario.raw["end"]["dateTime"] = NOW.isoformat()
    before = await scenario.service.get_event(ADMIN, scenario.raw["id"])
    assert before.can_mark
    assert (await scenario.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))).no_show


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["start", "end", "summary", "owner", "calendar"])
async def test_changed_occurrence_after_preview_never_marks_new_identity(scenario, field, monkeypatch):
    before = await scenario.service.get_event(ADMIN, scenario.raw["id"])
    if field in {"start", "end"}:
        value = dt.datetime.fromisoformat(scenario.raw[field]["dateTime"])
        scenario.raw[field]["dateTime"] = (value + dt.timedelta(microseconds=1)).isoformat()
    elif field == "summary":
        scenario.raw["summary"] = "Клиент записан (Different client)"
    elif field == "owner":
        scenario.raw["extendedProperties"]["private"]["telegram_chat_id"] = "902"
    else:
        monkeypatch.setattr(settings, "CALENDAR_ID", "different-calendar")
    with pytest.raises(attendance.AttendanceConflict):
        await scenario.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))


@pytest.mark.asyncio
async def test_cross_admin_stale_version_and_undo_tombstone_prevent_replay(scenario):
    s = scenario
    old = await s.service.get_event(ADMIN, s.raw["id"])
    marked = await s.service.set_no_show(OTHER, old.event_id, no_show=True, **preview(old))
    with pytest.raises(attendance.AttendanceConflict):
        await s.service.set_no_show(ADMIN, old.event_id, no_show=True, **preview(old))
    # A current same-value command is harmless and does not rotate the version.
    assert await s.service.set_no_show(ADMIN, old.event_id, no_show=True, **preview(marked)) == marked
    cleared = await s.service.set_no_show(ADMIN, old.event_id, no_show=False, **preview(marked))
    assert not cleared.no_show and cleared.version not in (None, marked.version)
    assert await s.service.set_no_show(ADMIN, old.event_id, no_show=False, **preview(cleared)) == cleared
    with pytest.raises(attendance.AttendanceConflict):
        await s.service.set_no_show(ADMIN, old.event_id, no_show=True, **preview(old))
    with s.db.get_session() as session:
        row = session.query(SessionAttendance).one()
        assert row.no_show == 0 and row.version == cleared.version


@pytest.mark.asyncio
async def test_independent_services_racing_one_preview_commit_only_one_mark(scenario):
    s = scenario
    before = await s.service.get_event(ADMIN, s.raw["id"])
    ready, count = asyncio.Event(), 0

    async def both_read(_):
        nonlocal count
        count += 1
        if count == 2:
            ready.set()
        await ready.wait()
        return deepcopy(s.raw)

    s.read.side_effect = both_read
    other = attendance.AttendanceService(s.db, clock=lambda: NOW)
    results = await asyncio.gather(
        s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before)),
        other.set_no_show(OTHER, before.event_id, no_show=True, **preview(before)), return_exceptions=True,
    )
    assert sum(isinstance(result, attendance.AttendanceConflict) for result in results) == 1
    assert sum(isinstance(result, attendance.AttendanceSnapshot) and result.no_show for result in results) == 1
    with s.db.get_session() as session:
        assert session.query(SessionAttendance).count() == 1


@pytest.mark.asyncio
async def test_shifted_event_does_not_inherit_or_erase_old_exception(scenario):
    s = scenario
    old = await s.service.get_event(ADMIN, s.raw["id"])
    marked = await s.service.set_no_show(ADMIN, old.event_id, no_show=True, **preview(old))
    for field in ("start", "end"):
        value = dt.datetime.fromisoformat(s.raw[field]["dateTime"])
        s.raw[field]["dateTime"] = (value - dt.timedelta(days=1)).isoformat()
    moved = await s.service.get_event(ADMIN, old.event_id)
    assert moved.version == marked.version and not moved.no_show
    assert not attendance.marked_occurrences(s.db, [s.raw], now=NOW)
    with pytest.raises(attendance.AttendanceConflict):
        await s.service.set_no_show(ADMIN, moved.event_id, no_show=False, **preview(moved))
    updated = await s.service.set_no_show(ADMIN, moved.event_id, no_show=True, **preview(moved))
    assert updated.no_show and updated.start == moved.start


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,expected", [(None, None), ("not-id", None), (True, None), ("-1", None),
                                           (str(2**63), None), (901, 901), ("00901", 901)])
async def test_optional_cleanup_owner_uses_only_valid_explicit_metadata(scenario, owner, expected):
    scenario.raw["extendedProperties"]["private"]["telegram_chat_id"] = owner
    before = await scenario.service.get_event(ADMIN, scenario.raw["id"])
    await scenario.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    with scenario.db.get_session() as session:
        assert session.query(SessionAttendance).one().chat_id == expected


@pytest.mark.asyncio
async def test_batch_is_exact_interval_identity_calendar_aware_and_chunked(scenario):
    s = scenario
    original = deepcopy(s.raw)
    before = await s.service.get_event(ADMIN, original["id"])
    await s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    assert attendance.marked_occurrences(s.db, [original], now=NOW.timestamp()) == frozenset({before.event_id})
    assert not attendance.marked_occurrences(s.db, [original], now=NOW, calendar_id="another-calendar")
    for field in ("start", "end", "summary", "owner", "status"):
        changed = deepcopy(original)
        if field in {"start", "end"}:
            value = dt.datetime.fromisoformat(changed[field]["dateTime"])
            changed[field]["dateTime"] = (value + dt.timedelta(microseconds=1)).isoformat()
        elif field == "summary":
            changed["summary"] = "Клиент записан (Other client)"
        elif field == "owner":
            changed["extendedProperties"]["private"]["telegram_chat_id"] = "902"
        else:
            changed["status"] = "cancelled"
        assert not attendance.marked_occurrences(s.db, [changed], now=NOW)
    shifted = deepcopy(original)
    shifted["summary"] = "Клиент записан (Other client)"
    assert not attendance.marked_occurrences(s.db, [original, shifted], now=NOW)
    queries = []
    def count(_, __, statement, ___, ____, _____):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement)
    sql_event.listen(s.db.engine, "before_cursor_execute", count)
    try:
        events = [original] + [calendar_event(f"other-{index}") for index in range(900)]
        assert attendance.marked_occurrences(s.db, events, now=NOW) == frozenset({before.event_id})
    finally:
        sql_event.remove(s.db.engine, "before_cursor_execute", count)
    assert len(queries) == 3
    for query in queries:
        selected = query.partition("FROM")[0]
        assert len(selected.split(",")) == 4
        assert all(f"session_attendance.{column}" in selected
                   for column in ("event_id", "start_iso", "end_iso", "identity"))
        assert all(f"session_attendance.{column}" not in selected
                   for column in ("calendar_key", "chat_id", "no_show", "version", "marked_by", "marked_at"))


def test_empty_or_future_batch_does_not_query_database(monkeypatch):
    db = Mock()
    digest = Mock(side_effect=AssertionError("Non-ended batch records do not need identity hashes"))
    monkeypatch.setattr(attendance, "hashlib", SimpleNamespace(sha256=digest))
    events = [calendar_event(f"future-{index}", offset=1) for index in range(900)]
    events.append(calendar_event("ongoing", offset=-0.5))
    assert not attendance.marked_occurrences(db, [], now=NOW, calendar_id="synthetic")
    assert not attendance.marked_occurrences(db, events, now=NOW, calendar_id="synthetic")
    digest.assert_not_called()
    db.get_session.assert_not_called()


@pytest.mark.asyncio
async def test_batch_hashes_only_ended_occurrences_including_exact_end_boundary(scenario, monkeypatch):
    s = scenario
    before = await s.service.get_event(ADMIN, s.raw["id"])
    await s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    boundary = calendar_event("ends-now")
    boundary["end"]["dateTime"] = NOW.isoformat()
    digest = Mock(wraps=attendance.hashlib.sha256)
    monkeypatch.setattr(attendance, "hashlib", SimpleNamespace(sha256=digest))
    events = [s.raw, boundary, calendar_event("future", offset=1), calendar_event("ongoing", offset=-0.5)]
    assert attendance.marked_occurrences(s.db, events, now=NOW) == frozenset({before.event_id})
    assert digest.call_count == 2
    # The interactive snapshot still needs an identity for a future meeting:
    # only the batch-read fast path may omit it.
    s.raw.update(calendar_event(offset=1))
    snapshot = await s.service.get_event(ADMIN, s.raw["id"])
    assert len(snapshot.identity) == 64 and not snapshot.can_mark
    assert digest.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["future", "ongoing", "just_after_end", "cancelled", "invalid"])
async def test_non_ended_or_invalid_duplicate_still_invalidates_saved_mark(scenario, other):
    s = scenario
    before = await s.service.get_event(ADMIN, s.raw["id"])
    await s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    conflict = deepcopy(s.raw)
    if other in {"future", "ongoing"}:
        conflict = calendar_event(offset=1 if other == "future" else -0.5)
    elif other == "just_after_end":
        conflict["end"]["dateTime"] = (NOW + dt.timedelta(microseconds=1)).isoformat()
    elif other == "cancelled":
        conflict["status"] = "cancelled"
    else:
        conflict["end"] = {}
    for order, events in (("original first", [s.raw, conflict]), ("conflict first", [conflict, s.raw])):
        assert not attendance.marked_occurrences(s.db, events, now=NOW), f"{other}: {order}"


@pytest.mark.asyncio
async def test_equivalent_timezone_does_not_detach_exact_instance(scenario):
    before = await scenario.service.get_event(ADMIN, scenario.raw["id"])
    await scenario.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    for field in ("start", "end"):
        value = dt.datetime.fromisoformat(scenario.raw[field]["dateTime"])
        scenario.raw[field]["dateTime"] = value.astimezone(dt.timezone(dt.timedelta(hours=3))).isoformat()
    assert (await scenario.service.get_event(ADMIN, before.event_id)).no_show
    assert attendance.marked_occurrences(scenario.db, [scenario.raw], now=NOW) == {before.event_id}


@pytest.mark.asyncio
async def test_storage_errors_are_sanitized_and_do_not_look_like_unmarked_success(scenario, monkeypatch):
    before = await scenario.service.get_event(ADMIN, scenario.raw["id"])
    monkeypatch.setattr(scenario.db, "get_session", Mock(side_effect=SQLAlchemyError("PRIVATE_SQL_AND_PARAMETERS")))
    with pytest.raises(attendance.AttendanceError) as error:
        await scenario.service.get_event(ADMIN, before.event_id)
    assert "PRIVATE" not in str(error.value)
    with pytest.raises(attendance.AttendanceError) as error:
        await scenario.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    assert "проверьте отметку" in str(error.value) and "PRIVATE" not in str(error.value)
    with pytest.raises(attendance.AttendanceError):
        attendance.marked_occurrences(scenario.db, [scenario.raw], now=NOW)


@pytest.mark.asyncio
async def test_ambiguous_local_commit_is_checked_by_reopening_not_replayed(scenario, monkeypatch):
    s = scenario
    before = await s.service.get_event(ADMIN, s.raw["id"])
    original = s.db.get_session

    @contextmanager
    def failing_session():
        with original() as session:
            yield session
        raise SQLAlchemyError("PRIVATE_FAILURE_AFTER_COMMIT")

    monkeypatch.setattr(s.db, "get_session", failing_session)
    with pytest.raises(attendance.AttendanceError):
        await s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    monkeypatch.setattr(s.db, "get_session", original)
    after = await attendance.AttendanceService(s.db, clock=lambda: NOW).get_event(ADMIN, before.event_id)
    assert after.no_show
    with pytest.raises(attendance.AttendanceConflict):
        await s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))


@pytest.mark.asyncio
async def test_failed_insert_rolls_back_and_can_be_retried_after_fresh_read(scenario):
    s = scenario
    before = await s.service.get_event(ADMIN, s.raw["id"])
    def fail(_, __, statement, ___, ____, _____):
        if statement.startswith("INSERT INTO session_attendance"):
            raise SQLAlchemyError("PRIVATE_INSERT_FAILURE")
    sql_event.listen(s.db.engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(attendance.AttendanceError):
            await s.service.set_no_show(ADMIN, before.event_id, no_show=True, **preview(before))
    finally:
        sql_event.remove(s.db.engine, "before_cursor_execute", fail)
    fresh = await s.service.get_event(ADMIN, before.event_id)
    assert fresh.version is None and not fresh.no_show
    assert (await s.service.set_no_show(ADMIN, fresh.event_id, no_show=True, **preview(fresh))).no_show
