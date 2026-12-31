"""Archive is organizational only, with versioned explicit administrative actions."""

import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import httpx
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from appointment_bot import client_archive
from appointment_bot import google_calendar_client
from appointment_bot.client_admin import ClientAdminRepository, ClientListChangedError
from appointment_bot.client_archive import ArchiveRejected, ClientArchiveService
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import (
    BlockedUser, Client, ClientArchive, PendingRecurringOperation, PendingReschedule, RecurringBooking,
    RecurringBookingSkip, SentReminder,
)
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.google_calendar_gateway import list_events as raw_list_events
from appointment_bot.repositories import ClientRepository, DatabaseOperationError, RecurringBookingRepository
from scenario_support import _clone_scenario_database


ADMIN = 1001
CLIENT = 101


@pytest.fixture
def scenario(tmp_path, mocker, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "archive.sqlite3")
    with db.get_session() as session:
        session.add_all([
            Client(chat_id=CLIENT, name="Алексей Synthetic", telegram_contact="@synthetic",
                   reminder_hours=24, second_reminder_hours=1),
            Client(chat_id=202, name="Другой Synthetic"),
        ])
        session.commit()
    clock = DEFAULT_TIMEZONE.localize(dt.datetime(2030, 1, 2, 12))

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)

    mocker.patch.object(client_archive, "dt", SimpleNamespace(datetime=FrozenDateTime, timedelta=dt.timedelta))
    calendar = mocker.patch.object(client_archive.calendar, "list_events", new_callable=AsyncMock, return_value=[])
    yield SimpleNamespace(db=db, service=ClientArchiveService(db), calendar=calendar, now=clock)
    db.engine.dispose()


def _event(s, identity="event-101", *, hours=24, owner="101", summary="Клиент записан: Synthetic"):
    start = s.now + dt.timedelta(hours=hours)
    return {"id": identity, "status": "confirmed", "summary": summary,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + dt.timedelta(hours=1)).isoformat()},
            "extendedProperties": {"private": {"telegram_chat_id": owner}}}


def _rule(s):
    with s.db.get_session() as session:
        session.add(RecurringBooking(id=7, chat_id=CLIENT, day_of_week=1, time="12:00", interval_weeks=2,
                                     anchor_date="2030-01-08"))
        session.commit()


def test_snapshot_materializes_inactive_marker_once_without_archiving(scenario):
    s = scenario
    _rule(s)
    first = s.service.snapshot(ADMIN, CLIENT)
    assert first == ClientArchiveService(s.db).snapshot(ADMIN, CLIENT)
    assert first.profile == (CLIENT, "Алексей Synthetic", "@synthetic", 24, 1, None)
    assert first.rule == (7, 1, "12:00", 2, "2030-01-08", None, None)
    assert not first.archived and len(first.version) == 32
    with s.db.get_session() as session:
        row = session.get(ClientArchive, CLIENT)
        assert row.archived == 0 and row.updated_by == ADMIN and row.updated_at > 0
        assert session.query(ClientArchive).count() == 1
    s.calendar.assert_not_awaited()


@pytest.mark.parametrize("admin,client", [(999, CLIENT), (True, CLIENT), (ADMIN, 0), (ADMIN, True),
                                          (ADMIN, "101"), (ADMIN, 2**63), (ADMIN, 999)])
def test_invalid_authority_or_missing_profile_cannot_prepare_marker(scenario, admin, client):
    with pytest.raises(ArchiveRejected):
        scenario.service.snapshot(admin, client)
    with scenario.db.get_session() as session:
        assert session.query(ClientArchive).count() == 0


def test_archive_restore_versions_prevent_stale_replay_and_aba(scenario):
    s = scenario
    initial = s.service.snapshot(ADMIN, CLIENT)
    archived = s.service.set_archived(ADMIN, initial, True)
    assert archived.archived and archived.version != initial.version
    with pytest.raises(ArchiveRejected):
        ClientArchiveService(s.db).set_archived(ADMIN, initial, True)
    with pytest.raises(ArchiveRejected):
        s.service.set_archived(ADMIN, archived, True)
    restored = ClientArchiveService(s.db).set_archived(ADMIN, archived, False)
    assert not restored.archived and restored.version not in (archived.version, initial.version)
    for old in (initial, archived):
        with pytest.raises(ArchiveRejected):
            s.service.set_archived(ADMIN, old, True)
    with s.db.get_session() as session:
        assert session.get(ClientArchive, CLIENT).version == restored.version
    s.calendar.assert_not_awaited()


@pytest.mark.parametrize("kind", ["cancellation", "replacement"])
def test_archive_is_only_a_list_filter_and_preserves_pending_recovery(scenario, kind):
    s = scenario
    _rule(s)
    with s.db.get_session() as session:
        session.add(PendingRecurringOperation(chat_id=CLIENT, kind=kind, payload='{"operation":"synthetic"}'))
        session.commit()
    before = s.service.snapshot(ADMIN, CLIENT)
    archived = s.service.set_archived(ADMIN, before, True)
    restored = s.service.set_archived(ADMIN, archived, False)
    assert restored.rule == before.rule and restored.profile == before.profile
    with s.db.get_session() as session:
        pending = session.get(PendingRecurringOperation, CLIENT)
        assert pending.kind == kind and pending.payload == '{"operation":"synthetic"}'
        assert session.get(RecurringBooking, 7) is not None
        assert session.get(BlockedUser, CLIENT) is None
    s.calendar.assert_not_awaited()


def test_independent_concurrent_confirmations_cannot_both_apply(scenario):
    s = scenario
    initial = s.service.snapshot(ADMIN, CLIENT)
    barrier = Barrier(2)

    def confirm():
        service = ClientArchiveService(s.db)
        barrier.wait(timeout=5)
        try:
            return service.set_archived(ADMIN, initial, True)
        except ArchiveRejected:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=10) for future in [pool.submit(confirm), pool.submit(confirm)]]
    applied = [result for result in results if result is not None]
    assert len(applied) == 1
    assert s.service.snapshot(ADMIN, CLIENT) == applied[0]


@pytest.mark.parametrize("field,value", [("name", "Changed"), ("telegram_contact", "@changed"),
                                         ("reminder_hours", 12), ("second_reminder_hours", None),
                                         ("timezone_name", "Asia/Bangkok")])
def test_changed_profile_rejects_confirmation(scenario, field, value):
    s = scenario
    before = s.service.snapshot(ADMIN, CLIENT)
    with s.db.get_session() as session:
        setattr(session.get(Client, CLIENT), field, value)
        session.commit()
    with pytest.raises(ArchiveRejected):
        s.service.set_archived(ADMIN, before, True)
    assert not s.service.snapshot(ADMIN, CLIENT).archived


def test_delete_recreate_identical_profile_invalidates_old_action(scenario):
    s = scenario
    before = s.service.snapshot(ADMIN, CLIENT)
    with s.db.get_session() as session:
        assert ClientRepository(session).delete_all_user_data(CLIENT)
        assert session.get(ClientArchive, CLIENT) is None
        session.add(Client(chat_id=CLIENT, name=before.name, telegram_contact="@synthetic",
                           reminder_hours=24, second_reminder_hours=1))
        session.commit()
    with pytest.raises(ArchiveRejected):
        s.service.set_archived(ADMIN, before, True)
    fresh = s.service.snapshot(ADMIN, CLIENT)
    assert fresh.profile == before.profile and fresh.version != before.version
    with pytest.raises(ArchiveRejected):
        s.service.set_archived(ADMIN, before, True)


@pytest.mark.parametrize("change", ["profile", "rule", "delete", "recreate", "archive", "aba", "calendar", "admin"])
@pytest.mark.asyncio
async def test_preview_rechecks_state_after_calendar_io(scenario, change, monkeypatch):
    s = scenario
    _rule(s)

    async def changing_calendar(*args, **kwargs):
        if change == "calendar":
            monkeypatch.setattr(settings, "CALENDAR_ID", "other-calendar@example.invalid")
        elif change == "admin":
            monkeypatch.setattr(settings, "ADMIN_IDS", [])
        elif change in ("archive", "aba"):
            archived = s.service.set_archived(ADMIN, s.service.snapshot(ADMIN, CLIENT), True)
            if change == "aba":
                s.service.set_archived(ADMIN, archived, False)
        else:
            with s.db.get_session() as session:
                if change == "profile":
                    session.get(Client, CLIENT).second_reminder_hours = None
                elif change == "rule":
                    session.get(RecurringBooking, 7).time = "13:00"
                else:
                    ClientRepository(session).delete_all_user_data(CLIENT)
                    if change == "recreate":
                        session.add(Client(chat_id=CLIENT, name="Алексей Synthetic", telegram_contact="@synthetic",
                                           reminder_hours=24, second_reminder_hours=1))
                session.commit()
        return [_event(s)]

    s.calendar.side_effect = changing_calendar
    with pytest.raises(ArchiveRejected):
        await s.service.preview(ADMIN, CLIENT)


@pytest.mark.asyncio
async def test_preview_bounded_owned_future_meetings_only_with_identical_deduplication(scenario):
    s = scenario
    first = _event(s, "first", hours=1)
    second = _event(s, "second", hours=2)
    s.calendar.return_value = [
        second, first, deepcopy(first),
        _event(s, "alter", summary="Alter: Synthetic"),
        _event(s, "no-owner", owner=None), _event(s, "int-owner", owner=101),
        _event(s, "padded-owner", owner="0101"), _event(s, "other", owner="202"),
        _event(s, "past", hours=-24), _event(s, "now", hours=0),
        _event(s, "limit", hours=365 * 24), _event(s, "after", hours=366 * 24),
        {**_event(s, "cancelled"), "status": "cancelled"}, {},
    ]
    preview = await s.service.preview(ADMIN, CLIENT)
    assert [meeting.event_id for meeting in preview.meetings] == ["first", "second"]
    assert preview.window_days == 365 and not preview.snapshot.archived
    s.calendar.assert_awaited_once()
    params = s.calendar.await_args.args[0]
    assert dt.datetime.fromisoformat(params["timeMin"]) == s.now
    assert dt.datetime.fromisoformat(params["timeMax"]) == s.now + dt.timedelta(days=365)
    assert params["privateExtendedProperty"] == "telegram_chat_id=101"
    assert params["showDeleted"] is False and params["singleEvents"] is True
    assert "extendedProperties" in params["fields"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["interval", "missing_id", "invalid_id", "non_dict", "conflicting_owner", "conflicting_time"])
async def test_unreadable_owned_or_ambiguous_meetings_never_mean_no_future_meetings(scenario, fault):
    good = _event(scenario)
    bad = deepcopy(good)
    if fault == "interval":
        bad["start"] = {"date": "2030-01-03"}
    elif fault == "missing_id":
        bad.pop("id")
    elif fault == "invalid_id":
        bad["id"] = []
    elif fault == "non_dict":
        bad = None
    elif fault == "conflicting_owner":
        bad["extendedProperties"]["private"]["telegram_chat_id"] = "202"
    else:
        bad = _event(scenario, hours=48)
    for observations in ([good, bad], [bad, good]):
        scenario.calendar.return_value = observations
        with pytest.raises(CalendarServiceError):
            await scenario.service.preview(ADMIN, CLIENT)
    assert not scenario.service.snapshot(ADMIN, CLIENT).archived


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, {"items": []}, CalendarServiceError("private source failure")])
async def test_calendar_failure_never_means_zero_future_meetings(scenario, response):
    if isinstance(response, Exception):
        scenario.calendar.side_effect = response
    else:
        scenario.calendar.return_value = response
    with pytest.raises(CalendarServiceError) as raised:
        await scenario.service.preview(ADMIN, CLIENT)
    assert "private source" not in str(raised.value)
    assert not scenario.service.snapshot(ADMIN, CLIENT).archived


@pytest.mark.asyncio
@pytest.mark.parametrize("items", [{}, "", None])
@pytest.mark.parametrize("previous_page", [False, True])
async def test_invalid_raw_calendar_items_abort_archive_preview(scenario, mocker, items, previous_page):
    s = scenario
    before = s.service.snapshot(ADMIN, CLIENT)
    mocker.patch.object(client_archive.calendar, "list_events", raw_list_events)
    mocker.patch.object(google_calendar_client, "get_valid_token", new_callable=AsyncMock,
                      return_value="synthetic")
    mocker.patch.object(google_calendar_client, "get_http_client", return_value=object())
    request = httpx.Request("GET", "https://example.invalid/calendar")
    responses = []
    if previous_page:
        responses.append(httpx.Response(200, request=request, json={
            "items": [_event(s)], "nextPageToken": "page-2",
        }))
    responses.append(httpx.Response(200, request=request, json={"items": items}))
    read = mocker.patch.object(google_calendar_client, "request_with_retry", new_callable=AsyncMock,
                              side_effect=responses)

    with pytest.raises(CalendarServiceError, match="Не удалось проверить будущие встречи"):
        await s.service.preview(ADMIN, CLIENT)

    assert read.await_count == len(responses)
    assert s.service.snapshot(ADMIN, CLIENT) == before


@pytest.mark.parametrize("operation", ["snapshot", "archive", "restore"])
def test_sql_failure_rolls_back_archive_only_and_redacts_details(scenario, operation):
    s = scenario
    expected = None if operation == "snapshot" else s.service.snapshot(ADMIN, CLIENT)
    if operation == "restore":
        expected = s.service.set_archived(ADMIN, expected, True)
    before = expected

    def fail(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith(("INSERT INTO client_archives", "UPDATE client_archives")):
            raise OperationalError(statement, parameters, RuntimeError("PRIVATE CLIENT DATA"))

    event.listen(s.db.engine, "after_cursor_execute", fail)
    try:
        with pytest.raises(DatabaseOperationError) as raised:
            if operation == "snapshot":
                s.service.snapshot(ADMIN, CLIENT)
            else:
                s.service.set_archived(ADMIN, expected, operation == "archive")
        assert "PRIVATE" not in str(raised.value) and raised.value.__suppress_context__
    finally:
        event.remove(s.db.engine, "after_cursor_execute", fail)
    with s.db.get_session() as session:
        if before is None:
            assert session.get(ClientArchive, CLIENT) is None
        else:
            assert s.service.snapshot(ADMIN, CLIENT) == before


def test_list_archive_filter_and_name_search_keep_pagination_separate(scenario):
    s = scenario
    with s.db.get_session() as session:
        session.add_all([Client(chat_id=303, name="Алексей Three"), Client(chat_id=404, name="Алексей Four")])
        session.commit()
    for client_id in (101, 303, 404):
        s.service.set_archived(ADMIN, s.service.snapshot(ADMIN, client_id), True)
    with s.db.get_session() as session:
        repo = ClientRepository(session)
        total, page, clients = repo.get_clients_page(0, 2)
        assert (total, page, [client.chat_id for client in clients]) == (1, 0, [202])
        total, page, clients = repo.get_clients_page(99, 2, archived=True, name_query="алексей")
        assert (total, page, [client.chat_id for client in clients]) == (3, 1, [404])
        assert repo.get_clients_page(0, 2, name_query="алексей") == (0, 0, [])
        with pytest.raises(ValueError):
            repo.get_clients_page(0, 2, archived=1)
    s.service.set_archived(ADMIN, s.service.snapshot(ADMIN, 303), False)
    with s.db.get_session() as session:
        total, _, clients = ClientRepository(session).get_clients_page(0, 10, name_query="Алексей")
        assert total == 1 and clients[0].chat_id == 303


def test_archiving_does_not_change_reminders_rules_broadcast_or_pending_operations(scenario):
    s = scenario
    _rule(s)
    with s.db.get_session() as session:
        session.add_all([RecurringBookingSkip(subscription_id=7, target_date="2030-01-08"),
                         SentReminder(event_id="sent", chat_id=CLIENT, reminder_hours=24)])
        session.commit()
        before_recipients = ClientRepository(session).get_all_chat_ids()
        before_reminders = ClientRepository(session).get_users_with_reminders()
        before_rules = RecurringBookingRepository(session).get_candidates()
    s.service.set_archived(ADMIN, s.service.snapshot(ADMIN, CLIENT), True)
    with s.db.get_session() as session:
        assert ClientRepository(session).get_all_chat_ids() == before_recipients
        assert ClientRepository(session).get_users_with_reminders() == before_reminders
        assert RecurringBookingRepository(session).get_candidates() == before_rules
        assert session.query(RecurringBookingSkip).count() == 1
        assert session.query(SentReminder).count() == 1
        assert session.get(BlockedUser, CLIENT) is None
        session.add(PendingReschedule(chat_id=CLIENT, payload='{"phase":"claim"}'))
        session.commit()
    s.service.set_archived(ADMIN, s.service.snapshot(ADMIN, CLIENT), False)
    with s.db.get_session() as session:
        assert session.get(PendingReschedule, CLIENT).payload == '{"phase":"claim"}'
    s.calendar.assert_not_awaited()


@pytest.mark.parametrize("target", [CLIENT, None])
def test_explicit_admin_delete_cleans_archive_and_invalidates_stale_delete_snapshot(scenario, target):
    s = scenario
    with s.db.get_session() as session:
        stale = ClientAdminRepository(session).snapshot(target)
    archived = s.service.set_archived(ADMIN, s.service.snapshot(ADMIN, CLIENT), True)
    with s.db.get_session() as session:
        with pytest.raises(ClientListChangedError):
            ClientAdminRepository(session).delete_confirmed(stale)
    # Restored tombstones must be included in explicit cleanup too.
    s.service.set_archived(ADMIN, archived, False)
    if target is None:
        with s.db.get_session() as session:
            session.add(ClientArchive(chat_id=909, archived=0, version="a" * 32, updated_at=1, updated_by=ADMIN))
            session.commit()
    with s.db.get_session() as session:
        repo = ClientAdminRepository(session)
        repo.delete_confirmed(repo.snapshot(target))
        assert session.query(ClientArchive).count() == 0


def test_malformed_or_unauthorized_set_never_writes(scenario):
    s = scenario
    before = s.service.snapshot(ADMIN, CLIENT)
    for admin, expected, archived in [(999, before, True), (ADMIN, {}, True), (ADMIN, before, 1),
                                      (ADMIN, replace(before, profile=()), True)]:
        with pytest.raises(ArchiveRejected):
            s.service.set_archived(admin, expected, archived)
    assert s.service.snapshot(ADMIN, CLIENT) == before
