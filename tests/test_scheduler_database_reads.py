"""Regression checks for bounded background reads on a real SQLite database."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from appointment_bot.database import Database
from appointment_bot.database_models import Client, ClientSessionLink, PendingRecurringOperation, PendingReschedule, RecurringBooking
from appointment_bot.repositories import (
    ClientRepository,
    DatabaseOperationError,
    RecurringBookingCandidate,
    RecurringBookingRepository,
)
from appointment_bot.scheduler_recurring import RecurringBookingScheduler
from appointment_bot.scheduler_reminders import ReminderScheduler


@pytest.fixture
def database():
    db = Database("sqlite:///:memory:")
    db.init_models()
    yield db
    db.engine.dispose()


@pytest.fixture
def reads(database):
    """Count actual reads and returned columns, without matching SQL formatting."""
    columns = []

    def record_read(connection, cursor, statement, parameters, context, executemany):
        if cursor.description is not None:
            columns.append(len(cursor.description))

    event.listen(database.engine, "after_cursor_execute", record_read)
    yield columns
    event.remove(database.engine, "after_cursor_execute", record_read)


@pytest.mark.parametrize("unrelated_clients", [0, 1000])
def test_candidates_read_only_subscription_data_in_one_query(
        database, reads, unrelated_clients,
):
    with database.get_session() as session:
        session.add_all([
            Client(chat_id=101, name="Анна", telegram_contact="@anna"),
            Client(chat_id=202, name="Борис", telegram_contact=None),
            RecurringBooking(id=11, chat_id=101, day_of_week=2, time="10:00"),
            RecurringBooking(id=22, chat_id=202, day_of_week=4, time="12:00"),
            RecurringBooking(id=33, chat_id=303, day_of_week=1, time="09:00"),
        ])
        session.add_all([
            Client(chat_id=10000 + index, name="Без подписки", reminder_hours=3)
            for index in range(unrelated_clients)
        ])
        session.commit()
    reads.clear()

    with database.get_session() as session:
        candidates = RecurringBookingRepository(session).get_candidates()
        # No full Client/RecurringBooking ORM instances were loaded.
        assert not session.identity_map

    assert reads == [10]
    # Scalar snapshots remain usable after the database session closes.
    assert candidates == [
        RecurringBookingCandidate(11, 101, 2, "10:00", "Анна", "@anna"),
        RecurringBookingCandidate(22, 202, 4, "12:00", "Борис", None),
    ]


def test_scheduler_snapshot_is_fresh_and_keeps_rule_freshness_check(database, reads):
    with database.get_session() as session:
        session.add(Client(chat_id=101, name="Анна"))
        session.add(RecurringBooking(id=11, chat_id=101, day_of_week=2, time="10:00"))
        session.commit()
    scheduler = RecurringBookingScheduler(database, AsyncMock())
    reads.clear()

    original = scheduler._load_recurring_candidates()[0]

    # One orphan check and one joined snapshot query, regardless of client count.
    assert reads == [2, 10]
    with database.get_session() as session:
        session.query(RecurringBooking).filter_by(id=11).update({"time": "11:00"})
        session.query(Client).filter_by(chat_id=101).update({"name": "Новое имя"})
        session.commit()
    assert scheduler._subscription_is_current(original) is False
    assert scheduler._load_recurring_candidates() == [
        RecurringBookingCandidate(11, 101, 2, "11:00", "Новое имя", None),
    ]


@pytest.fixture
def current_rule(database):
    candidate = RecurringBookingCandidate(11, 101, 0, "10:00", "Synthetic", None,
                                         1, "2026-09-28", 3, "12:00")
    fields = ("id", "chat_id", "day_of_week", "time", "interval_weeks", "anchor_date",
              "second_day_of_week", "second_time")
    with database.get_session() as session, session.begin():
        session.add(Client(chat_id=101, name="Synthetic"))
        session.add(RecurringBooking(**{field: getattr(candidate, field) for field in fields}))
    return RecurringBookingScheduler(database, AsyncMock()), candidate


@pytest.mark.parametrize("pending", ["none", "reschedule", "recurring", "both", "unrelated"])
def test_recurring_freshness_reads_rule_and_pending_guards_once(
        database, reads, current_rule, mocker, pending,
):
    scheduler, candidate = current_rule
    with database.get_session() as session, session.begin():
        if pending in {"reschedule", "both", "unrelated"}:
            session.add(PendingReschedule(chat_id=202 if pending == "unrelated" else 101, payload="Private journal"))
        if pending in {"recurring", "both", "unrelated"}:
            session.add(PendingRecurringOperation(chat_id=202 if pending == "unrelated" else 101,
                                                  kind="cancellation", payload="Private journal"))
    session = database.get_session()
    mocker.patch.object(database, "get_session", return_value=session)
    close = mocker.spy(session, "close")
    loaded = []
    event.listen(session, "loaded_as_persistent", lambda _session, row: loaded.append(type(row)))
    reads.clear()

    assert scheduler._subscription_is_current(candidate) is (pending in {"none", "unrelated"})

    assert reads == [8]  # Seven identity fields and one membership-only boolean.
    assert loaded == []
    close.assert_called_once()


def test_recurring_freshness_uses_indexed_pending_lookups(database, current_rule):
    scheduler, candidate = current_rule
    with database.get_session() as session, session.begin():
        session.add_all(PendingReschedule(chat_id=chat_id, payload="Synthetic journal")
                        for chat_id in range(1000, 2000))
        session.add_all(PendingRecurringOperation(chat_id=chat_id, kind="cancellation", payload="Synthetic journal")
                        for chat_id in range(1000, 2000))
    statements = []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        statements.append((statement, parameters))

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        assert scheduler._subscription_is_current(candidate)
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)
    assert len(statements) == 1
    statement, parameters = statements[0]
    with database.engine.connect() as connection:
        plan = [row[3].lower() for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)]
    for table in ("pending_reschedules", "pending_recurring_operations"):
        lookups = [step for step in plan if table in step]
        assert lookups and not any("scan " in step for step in lookups)
        assert all("search " in step and "chat_id=?" in step for step in lookups)


@pytest.mark.parametrize("changed", [
    {"id": 12}, {"day_of_week": 2, "anchor_date": "2026-09-30"}, {"time": "11:00"},
    {"interval_weeks": 2, "second_day_of_week": None, "second_time": None},
    {"anchor_date": "2026-10-05"}, {"second_day_of_week": 4}, {"second_time": "13:00"}, None,
])
def test_recurring_freshness_rechecks_every_rule_identity_field(database, reads, current_rule, changed):
    scheduler, candidate = current_rule
    assert scheduler._subscription_is_current(candidate)
    with database.get_session() as session, session.begin():
        rule = session.query(RecurringBooking).filter_by(chat_id=101)
        if changed is None:
            rule.delete()
        else:
            rule.update(changed)
    reads.clear()

    assert not scheduler._subscription_is_current(candidate)
    assert reads == [8]


def test_recurring_freshness_database_failure_is_sanitized_and_closes_session(
        database, current_rule, mocker, caplog,
):
    import traceback

    scheduler, candidate = current_rule
    session = database.get_session()
    mocker.patch.object(database, "get_session", return_value=session)
    mocker.patch.object(session, "query", side_effect=SQLAlchemyError("PRIVATE journal or query parameters"))
    close = mocker.spy(session, "close")

    with pytest.raises(DatabaseOperationError) as raised:
        scheduler._subscription_is_current(candidate)

    assert raised.value.__suppress_context__ is True
    assert "PRIVATE" not in "".join(traceback.format_exception(raised.value)) + caplog.text
    assert "operation=RecurringBookingScheduler._subscription_is_current" in caplog.text
    close.assert_called_once()


@pytest.mark.asyncio
async def test_no_subscriptions_skip_calendar_even_with_many_clients(
        database, reads, mocker,
):
    with database.get_session() as session:
        session.add_all([Client(chat_id=index, name="Клиент") for index in range(1000)])
        session.commit()
    appointments = mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
    )
    slots = mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
    )
    scheduler = RecurringBookingScheduler(database, AsyncMock())
    reads.clear()

    await scheduler.process_recurring_bookings(SimpleNamespace(bot=AsyncMock()))

    assert reads == [2, 10]
    appointments.assert_not_awaited()
    slots.assert_not_awaited()


def test_reminder_query_excludes_disabled_values_without_loading_profiles(database, reads):
    with database.get_session() as session:
        session.add_all([
            Client(chat_id=index, name="Клиент", reminder_hours=hours)
            for index, hours in enumerate([None, 0, -3, 1, 3, 24])
        ])
        session.commit()
    reads.clear()

    with database.get_session() as session:
        users = ClientRepository(session).get_users_with_reminders()
        assert not session.identity_map

    assert set(users) == {(3, 1), (4, 3), (5, 24)}
    assert reads == [3]


@pytest.mark.asyncio
async def test_disabled_reminders_skip_calendar_and_delivery(database, reads, mocker):
    with database.get_session() as session:
        session.add_all([
            Client(chat_id=index, name="Клиент", reminder_hours=hours)
            for index, hours in enumerate([None, 0, -3])
        ])
        session.commit()
    appointments = mocker.patch(
        "appointment_bot.scheduler_reminders.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    reads.clear()

    await ReminderScheduler(database).check_and_send_reminders(SimpleNamespace(bot=bot))

    assert reads == [3]
    appointments.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("unrelated_clients", [0, 1000])
def test_reminder_freshness_reads_only_settings_and_link_for_the_recipient(database, reads, unrelated_clients):
    url = "https://www.remotemdr.com/ru/session/" + "a" * 24
    with database.get_session() as session:
        session.add(Client(chat_id=101, name="Synthetic", reminder_hours=24, second_reminder_hours=1))
        session.add(ClientSessionLink(chat_id=101, url=url, version="a" * 32, updated_at=1, updated_by=1001))
        session.add_all([
            Client(chat_id=10000 + index, name="Synthetic", reminder_hours=3)
            for index in range(unrelated_clients)
        ])
        session.commit()
    scheduler = ReminderScheduler(database)
    reads.clear()

    assert scheduler._current_delivery(101, 1, 1800) == (True, url)
    assert reads == [3]
    with database.get_session() as session:
        session.query(Client).filter_by(chat_id=101).update({"second_reminder_hours": None})
        session.commit()
    reads.clear()

    assert scheduler._current_delivery(101, 1, 1800) == (False, None)
    assert reads == [3]


@pytest.mark.asyncio
async def test_candidate_read_failure_stops_scan_and_closes_session(database, mocker, caplog):
    import traceback

    session = database.get_session()
    mocker.patch.object(database, "get_session", return_value=session)
    mocker.patch.object(RecurringBookingRepository, "delete_orphans", return_value=[])
    mocker.patch.object(session, "query", side_effect=SQLAlchemyError("read failed"))
    close = mocker.spy(session, "close")
    appointments = mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
    )
    booking = AsyncMock()
    scheduler = RecurringBookingScheduler(database, booking)

    with pytest.raises(DatabaseOperationError) as raised:
        await scheduler.process_recurring_bookings(SimpleNamespace(bot=AsyncMock()))

    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True
    rendered = "".join(traceback.format_exception(raised.value))
    assert "read failed" not in rendered + caplog.text
    assert "operation=RecurringBookingRepository.get_candidates" in caplog.text
    close.assert_called_once()
    appointments.assert_not_awaited()
    booking.book_appointment.assert_not_awaited()
    assert not scheduler._scan_lock.locked()
