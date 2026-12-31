"""Local no-show records migrate atomically and never rewrite historical tables."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from appointment_bot.database_models import SessionAttendance
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from test_therapist_absence_migration_atomicity import _assert_legacy_preserved, _fail_at, _snapshot


BASE, TARGET, TABLE = "0013_therapist_digests", "0014_session_attendance", "session_attendance"
VALID = dict(calendar_key="synthetic-calendar", event_id="synthetic-instance", start_iso="2035-01-10T12:00:00.123456+00:00",
             end_iso="2035-01-10T13:00:00.123456+00:00", identity="a" * 64, chat_id=101,
             no_show=1, version="b" * 32, marked_by=909, marked_at=1)


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'attendance-migration.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (101, 'Synthetic legacy')")
        connection.exec_driver_sql("INSERT INTO recurring_bookings (chat_id, day_of_week, time) VALUES (101, 2, '12:00')")
        connection.exec_driver_sql("INSERT INTO pending_reschedules (chat_id, payload) VALUES (101, '{\"synthetic\":true}')")
        connection.exec_driver_sql("INSERT INTO appointment_activity (key, chat_id, action, created_at) VALUES ('synthetic-old', 101, 'booked', 1)")
        connection.exec_driver_sql(
            "INSERT INTO therapist_digest_preferences (admin_id,kind,enabled,minute,weekday,month_day,version,activated_at) VALUES (909,'day',1,540,0,0,?,1)",
            ("c" * 32,),
        )
        connection.exec_driver_sql("CREATE TABLE legacy_extra (id INTEGER PRIMARY KEY, value BLOB)")
        connection.exec_driver_sql("CREATE INDEX legacy_extra_value ON legacy_extra(value)")
        connection.exec_driver_sql("INSERT INTO legacy_extra VALUES (1, X'0001'), (2, NULL)")
    yield engine
    engine.dispose()


def _insert(engine, **overrides):
    with engine.begin() as connection:
        connection.execute(SessionAttendance.__table__.insert(), {**VALID, **overrides})


def _downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def test_upgrade_preserves_all_prior_rows_objects_and_adds_no_marks(legacy):
    before = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, before)
    assert _snapshot(legacy)[1][TABLE] == {}
    _insert(legacy)
    after = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    assert _snapshot(legacy) == after


def test_empty_database_has_no_inferred_absences(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'empty.sqlite3').as_posix()}")
    try:
        assert upgrade_database(engine, TARGET) == TARGET
        before = _snapshot(engine)
        assert before[1][TABLE] == {}
        assert upgrade_database(engine, TARGET) == TARGET
        assert _snapshot(engine) == before
    finally:
        engine.dispose()


UPGRADE_FAILURES = [("after", "CREATE TABLE session_attendance"), ("after", "CREATE INDEX ix_session_attendance_client"),
                    ("before", "UPDATE alembic_version"), ("after", "UPDATE alembic_version")]
DOWNGRADE_FAILURES = [("after", "DROP TABLE session_attendance"), ("before", "UPDATE alembic_version"),
                      ("after", "UPDATE alembic_version")]


@pytest.mark.parametrize("point", UPGRADE_FAILURES)
def test_failed_upgrade_restores_schema_and_revision_then_can_retry(legacy, point):
    before = _snapshot(legacy)
    with _fail_at(legacy, point, TARGET):
        upgrade_database(legacy, TARGET)
    assert current_revision(legacy) == BASE and _snapshot(legacy) == before
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, before)


@pytest.mark.parametrize("point", DOWNGRADE_FAILURES)
def test_failed_empty_downgrade_rolls_back_ddl_and_version(legacy, point):
    original = _snapshot(legacy)
    upgrade_database(legacy, TARGET)
    before = _snapshot(legacy)
    with _fail_at(legacy, point, BASE):
        _downgrade(legacy)
    assert current_revision(legacy) == TARGET and _snapshot(legacy) == before
    _downgrade(legacy)
    assert current_revision(legacy) == BASE and _snapshot(legacy) == original


@pytest.mark.parametrize("no_show", [0, 1])
def test_downgrade_refuses_active_marks_and_undo_tombstones(legacy, no_show):
    upgrade_database(legacy, TARGET)
    _insert(legacy, no_show=no_show)
    before = _snapshot(legacy)
    with pytest.raises(RuntimeError, match="Cannot downgrade"):
        _downgrade(legacy)
    assert current_revision(legacy) == TARGET and _snapshot(legacy) == before


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_migration_preserves_callers_transaction(legacy, direction):
    if direction == "downgrade":
        upgrade_database(legacy, TARGET)
    before = _snapshot(legacy)
    with legacy.connect() as connection:
        transaction = connection.begin()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        if direction == "upgrade":
            command.upgrade(_make_config(connection), TARGET)
        else:
            command.downgrade(_make_config(connection), BASE)
        assert connection.connection.driver_connection.in_transaction
        transaction.rollback()
    assert _snapshot(legacy) == before


def _schema(engine):
    inspector = inspect(engine)
    return (
        [(column["name"], str(column["type"]), column["nullable"], column["default"])
         for column in inspector.get_columns(TABLE)],
        inspector.get_pk_constraint(TABLE)["constrained_columns"],
        {check["name"]: " ".join(check["sqltext"].split()) for check in inspector.get_check_constraints(TABLE)},
        [(item["name"], item["column_names"], item["unique"]) for item in inspector.get_indexes(TABLE)],
    )


def test_model_and_migration_match_without_contact_or_name_columns(legacy):
    upgrade_database(legacy, TARGET)
    engine = create_engine("sqlite://")
    try:
        SessionAttendance.__table__.create(engine)
        assert _schema(legacy) == _schema(engine)
        columns, pk, checks, indexes = _schema(legacy)
        assert pk == ["calendar_key", "event_id"]
        assert {name for name, _, nullable, _ in columns if nullable} == {"chat_id"}
        assert all(default is None for _, _, _, default in columns)
        assert not {"name", "summary", "contact", "telegram_contact", "description"} & {name for name, *_ in columns}
        assert len(checks) == 7
        assert indexes == [("ix_session_attendance_client", ["chat_id"], 0)]
    finally:
        engine.dispose()


@pytest.mark.parametrize("overrides", [{"no_show": -1}, {"no_show": 2}, {"marked_by": 0}, {"marked_at": -1},
                                     {"chat_id": -1}, {"identity": "a" * 63}, {"version": "b" * 31},
                                     {"end_iso": VALID["start_iso"]}]
                         + [{field: None} for field in VALID if field != "chat_id"])
def test_invalid_records_rejected_without_partial_rows(legacy, overrides):
    upgrade_database(legacy, TARGET)
    with pytest.raises(IntegrityError):
        _insert(legacy, **overrides)
    assert _snapshot(legacy)[1][TABLE] == {}


def test_calendar_namespace_and_instance_ids_are_independent_without_client_fk(legacy):
    upgrade_database(legacy, TARGET)
    _insert(legacy)
    _insert(legacy, calendar_key="other-calendar", chat_id=None)
    _insert(legacy, event_id="other-instance", chat_id=99999)
    before = _snapshot(legacy)
    with pytest.raises(IntegrityError):
        _insert(legacy)
    assert _snapshot(legacy) == before
    assert sum(before[1][TABLE].values()) == 3
