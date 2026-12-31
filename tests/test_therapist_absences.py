"""Date exclusions are reversible SQLite state, never Calendar cancellation."""

import asyncio
import datetime as dt

import pytest
from alembic import command
from sqlalchemy import inspect

from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database import Database
from appointment_bot.database_models import AppointmentActivity, RecurringBooking, TherapistAbsence
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.therapist_absences import TherapistAbsenceRejected, TherapistAbsenceService, TherapistUnavailableError


ADMIN = 909


@pytest.fixture
def absence(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN])
    db = Database(f"sqlite:///{(tmp_path / 'absence.sqlite3').as_posix()}")
    upgrade_database(db.engine, "0011_therapist_workspace")
    yield TherapistAbsenceService(db)
    db.engine.dispose()


def day(offset=2):
    return (dt.datetime.now(DEFAULT_TIMEZONE).date() + dt.timedelta(days=offset)).isoformat()


def times(date, hour=12, length=60):
    start = DEFAULT_TIMEZONE.localize(dt.datetime.combine(dt.date.fromisoformat(date), dt.time(hour)))
    return {"dateTime": start.isoformat()}, {"dateTime": (start + dt.timedelta(minutes=length)).isoformat()}


@pytest.mark.asyncio
async def test_preview_save_restart_remove_do_not_change_existing_profile_or_rule(absence):
    # Keep historical fixture columns independent of today's Client ORM.
    with absence.db.engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (101, 'Synthetic client')")
    with absence.db.get_session() as session:
        session.add(RecurringBooking(chat_id=101, day_of_week=2, time="12:00"))
        session.commit()
    preview = absence.preview(ADMIN, day(), day(4))
    assert absence.list_absences(ADMIN) == []
    saved = await absence.save(ADMIN, preview)
    restarted = TherapistAbsenceService(absence.db)
    assert restarted.list_absences(ADMIN) == [saved]
    assert restarted.operation_lock is absence.operation_lock
    removal = restarted.preview_remove(ADMIN, saved["id"])
    assert await restarted.remove(ADMIN, removal)
    assert restarted.list_absences(ADMIN) == []
    with absence.db.engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT name FROM clients WHERE chat_id=101").scalar_one() == "Synthetic client"
    with absence.db.get_session() as session:
        rule = session.query(RecurringBooking).one()
        assert (rule.chat_id, rule.day_of_week, rule.time) == (101, 2, "12:00")
    with pytest.raises(TherapistAbsenceRejected):
        await absence.remove(ADMIN, removal)


@pytest.mark.asyncio
async def test_stale_confirmation_cannot_override_new_dates(absence):
    first = absence.preview(ADMIN, day(), day())
    stale = absence.preview(ADMIN, day(5), day(5))
    saved = await absence.save(ADMIN, first)
    with pytest.raises(TherapistAbsenceRejected):
        await absence.save(ADMIN, stale)
    with pytest.raises(TherapistAbsenceRejected):
        await absence.save(ADMIN, first)
    removal = absence.preview_remove(ADMIN, saved["id"])
    await absence.save(ADMIN, absence.preview(ADMIN, day(3), day(3)))
    with pytest.raises(TherapistAbsenceRejected):
        await absence.remove(ADMIN, removal)
    assert len(absence.list_absences(ADMIN)) == 2


@pytest.mark.parametrize("first,last", [("bad", day()), (day(), "2026-99-99"),
                                        (day(), day(1)), (day(-1), day()), (day(), day(368)),
                                        ("9999-12-31", "9999-12-31")])
def test_invalid_ranges_are_rejected(absence, first, last):
    with pytest.raises(TherapistAbsenceRejected):
        absence.preview(ADMIN, first, last)


@pytest.mark.asyncio
async def test_inclusive_dates_half_open_boundaries_and_cross_midnight(absence):
    await absence.save(ADMIN, absence.preview(ADMIN, day(), day(3)))
    absence.ensure_available(*times(day(1), 23))  # ends exactly at first midnight
    absence.ensure_available(*times(day(4), 0))  # first instant after final date
    for interval in (times(day(), 0), times(day(3), 23), times(day(1), 23, 61)):
        with pytest.raises(TherapistUnavailableError):
            absence.ensure_available(*interval)
    with pytest.raises(TherapistAbsenceRejected):
        absence.preview(ADMIN, day(3), day(5))
    await absence.save(ADMIN, absence.preview(ADMIN, day(4), day(4)))
    assert len(absence.list_absences(ADMIN)) == 2


@pytest.mark.asyncio
async def test_filters_preserve_slot_content_and_reject_invalid_intervals(absence):
    await absence.save(ADMIN, absence.preview(ADMIN, day(), day()))
    def slot(date):
        start, end = times(date)
        return {"event_id": date, "start_obj": start, "end_obj": end, "recommended": True}
    blocked, allowed = slot(day()), slot(day(3))
    assert absence.filter_slots({day(): [blocked], day(3): [allowed, {}]}) == {day(3): [allowed]}
    assert absence.filter_day_slots([blocked, allowed, {}]) == [allowed]
    with pytest.raises(TherapistUnavailableError):
        absence.ensure_available({"date": day()}, {"date": day(3)})


@pytest.mark.asyncio
async def test_unauthorized_operations_do_not_access_database(absence, monkeypatch):
    monkeypatch.setattr(absence.db, "get_session", lambda: pytest.fail("unauthorized database access"))
    for operation in (lambda: absence.list_absences(101), lambda: absence.preview(101, day(), day()),
                      lambda: absence.preview_remove(101, 1)):
        with pytest.raises(TherapistAbsenceRejected):
            operation()
    with pytest.raises(TherapistAbsenceRejected):
        await absence.save(101, {})
    with pytest.raises(TherapistAbsenceRejected):
        await absence.remove(101, {})


@pytest.mark.asyncio
async def test_saves_wait_for_shared_calendar_write_lock(absence):
    preview = absence.preview(ADMIN, day(), day())
    async with absence.operation_lock:
        pending = asyncio.create_task(TherapistAbsenceService(absence.db).save(ADMIN, preview))
        await asyncio.sleep(0)
        assert not pending.done()
        assert absence.list_absences(ADMIN) == []
    await pending
    assert len(absence.list_absences(ADMIN)) == 1


@pytest.mark.parametrize("table", ["absence", "activity"])
def test_workspace_downgrade_refuses_data_loss(absence, table):
    with absence.db.get_session() as session:
        if table == "absence":
            session.add(TherapistAbsence(from_on=day(), through_on=day(), created_by=ADMIN, created_at=1))
        else:
            session.add(AppointmentActivity(key="synthetic", chat_id=101, action="booked", created_at=1))
        session.commit()
    with absence.db.engine.connect() as connection, pytest.raises(RuntimeError, match="Cannot downgrade"):
        command.downgrade(_make_config(connection), "0010_recurring_frequency")
    assert current_revision(absence.db.engine) == "0011_therapist_workspace"
    assert {"therapist_absences", "appointment_activity"} <= set(inspect(absence.db.engine).get_table_names())


def test_upgrade_and_empty_downgrade_preserve_existing_clients(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'upgrade.sqlite3').as_posix()}")
    try:
        upgrade_database(db.engine, "0010_recurring_frequency")
        with db.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (101, 'Synthetic preserved')")
        upgrade_database(db.engine, "0011_therapist_workspace")
        assert current_revision(db.engine) == "0011_therapist_workspace"
        assert {index["name"] for index in inspect(db.engine).get_indexes("appointment_activity")} == {
            "ix_appointment_activity_client_created",
        }
        with db.engine.connect() as connection:
            command.downgrade(_make_config(connection), "0010_recurring_frequency")
        with db.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT name FROM clients WHERE chat_id=101").scalar_one() == "Synthetic preserved"
    finally:
        db.engine.dispose()
