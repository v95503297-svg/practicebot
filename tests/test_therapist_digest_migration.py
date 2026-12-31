"""Opt-in digest settings migrate atomically without altering existing data."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from appointment_bot.database_models import TherapistDigestPreference
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from test_therapist_absence_migration_atomicity import _assert_legacy_preserved, _fail_at, _snapshot


BASE = "0012_client_session_links"
TARGET = "0013_therapist_digests"
TABLE = "therapist_digest_preferences"
VALID = dict(
    admin_id=909, kind="day", enabled=0, minute=540, weekday=0, month_day=0,
    version="a" * 32, activated_at=1, last_period=None, last_expires_at=None,
)


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'digests.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (101, 'Synthetic legacy')")
        connection.exec_driver_sql("INSERT INTO recurring_bookings (chat_id, day_of_week, time) VALUES (101, 2, '12:00')")
        connection.exec_driver_sql("INSERT INTO pending_reschedules (chat_id, payload) VALUES (101, '{\"synthetic\":true}')")
        connection.exec_driver_sql("INSERT INTO appointment_activity (key, chat_id, action, created_at) VALUES ('synthetic-old', 101, 'booked', 1)")
        connection.exec_driver_sql("INSERT INTO client_booking_state (chat_id, first_operation, setup_token, created_at) VALUES (101, 'synthetic-first', ?, 1)", ("b" * 32,))
        connection.exec_driver_sql(
            "INSERT INTO client_session_links (chat_id, url, session_key, version, updated_at, updated_by) VALUES (101, ?, ?, ?, 1, 909)",
            ("https://example.invalid/synthetic", "c" * 24, "d" * 32),
        )
        connection.exec_driver_sql("CREATE TABLE legacy_extra (id INTEGER PRIMARY KEY, value BLOB)")
        connection.exec_driver_sql("CREATE INDEX legacy_extra_value ON legacy_extra(value)")
        connection.exec_driver_sql("INSERT INTO legacy_extra VALUES (1, X'0001'), (2, NULL)")
    yield engine
    engine.dispose()


def _downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def _insert(engine, **overrides):
    values = {**VALID, **overrides}
    with engine.begin() as connection:
        connection.execute(TherapistDigestPreference.__table__.insert(), values)


def test_upgrade_preserves_every_existing_value_and_leaves_preferences_empty(legacy):
    before = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, before)
    assert TABLE in inspect(legacy).get_table_names()
    assert _snapshot(legacy)[1][TABLE] == {}
    _insert(legacy, enabled=1, last_period="2030-01-02", last_expires_at=10)
    completed = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    assert _snapshot(legacy) == completed


def test_empty_database_migrates_without_creating_preferences(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'empty.sqlite3').as_posix()}")
    try:
        assert upgrade_database(engine, TARGET) == TARGET
        before = _snapshot(engine)
        assert before[1][TABLE] == {}
        assert upgrade_database(engine, TARGET) == TARGET
        assert _snapshot(engine) == before
    finally:
        engine.dispose()


UPGRADE_FAILURES = [
    ("after", "CREATE TABLE therapist_digest_preferences"),
    ("before", "UPDATE alembic_version"), ("after", "UPDATE alembic_version"),
]
DOWNGRADE_FAILURES = [
    ("after", "DROP TABLE therapist_digest_preferences"),
    ("before", "UPDATE alembic_version"), ("after", "UPDATE alembic_version"),
]


@pytest.mark.parametrize("point", UPGRADE_FAILURES)
def test_upgrade_failure_preserves_ddl_rows_and_revision_and_can_retry(legacy, point):
    before = _snapshot(legacy)
    with _fail_at(legacy, point, TARGET):
        upgrade_database(legacy, TARGET)
    assert current_revision(legacy) == BASE
    assert _snapshot(legacy) == before
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, before)


@pytest.mark.parametrize("point", UPGRADE_FAILURES)
def test_empty_database_upgrade_can_resume_after_interruption(tmp_path, point):
    engine = create_engine(f"sqlite:///{(tmp_path / 'interrupted.sqlite3').as_posix()}")
    try:
        with _fail_at(engine, point, TARGET):
            upgrade_database(engine, TARGET)
        assert current_revision(engine) == BASE
        assert TABLE not in inspect(engine).get_table_names()
        assert upgrade_database(engine, TARGET) == TARGET
        assert _snapshot(engine)[1][TABLE] == {}
    finally:
        engine.dispose()


@pytest.mark.parametrize("point", DOWNGRADE_FAILURES)
def test_empty_downgrade_failure_restores_schema_and_revision(legacy, point):
    old = _snapshot(legacy)
    upgrade_database(legacy, TARGET)
    before = _snapshot(legacy)
    with _fail_at(legacy, point, BASE):
        _downgrade(legacy)
    assert current_revision(legacy) == TARGET
    assert _snapshot(legacy) == before
    _downgrade(legacy)
    assert current_revision(legacy) == BASE
    assert _snapshot(legacy) == old


@pytest.mark.parametrize("enabled", [0, 1])
def test_nonempty_downgrade_refuses_to_erase_even_disabled_settings(legacy, enabled):
    upgrade_database(legacy, TARGET)
    _insert(legacy, enabled=enabled, last_period="2030-01-02", last_expires_at=10)
    before = _snapshot(legacy)
    with pytest.raises(RuntimeError, match="Cannot downgrade"):
        _downgrade(legacy)
    assert current_revision(legacy) == TARGET
    assert _snapshot(legacy) == before


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_revision_preserves_callers_open_transaction(legacy, direction):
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
        assert (TABLE in inspect(connection).get_table_names()) == (direction == "upgrade")
        transaction.rollback()
    assert _snapshot(legacy) == before


def _schema(engine):
    inspector = inspect(engine)
    columns = [
        (column["name"], str(column["type"]), column["nullable"], column["default"])
        for column in inspector.get_columns(TABLE)
    ]
    checks = {
        check["name"]: " ".join(check["sqltext"].split())
        for check in inspector.get_check_constraints(TABLE)
    }
    return columns, inspector.get_pk_constraint(TABLE)["constrained_columns"], checks


def test_migration_matches_model_columns_primary_key_and_checks(legacy):
    upgrade_database(legacy, TARGET)
    model_engine = create_engine("sqlite://")
    try:
        TherapistDigestPreference.__table__.create(model_engine)
        assert _schema(legacy) == _schema(model_engine)
        columns, pk, checks = _schema(legacy)
        assert pk == ["admin_id", "kind"]
        assert {name for name, _, nullable, _ in columns if nullable} == {"last_period", "last_expires_at"}
        assert all(default is None for _, _, _, default in columns)
        assert set(checks) == {
            "ck_therapist_digest_enabled", "ck_therapist_digest_minute", "ck_therapist_digest_weekday",
            "ck_therapist_digest_month_day", "ck_therapist_digest_kind",
        }
    finally:
        model_engine.dispose()


@pytest.mark.parametrize("overrides", [
    {"enabled": -1}, {"enabled": 2}, {"minute": -1}, {"minute": 1440},
    {"weekday": -1}, {"weekday": 7}, {"month_day": -1}, {"month_day": 2},
    {"kind": "unknown"}, {"kind": "DAY"},
] + [{field: None} for field in ("admin_id", "kind", "enabled", "minute", "weekday", "month_day", "version", "activated_at")])
def test_preferences_reject_out_of_range_and_missing_required_values(legacy, overrides):
    upgrade_database(legacy, TARGET)
    with pytest.raises(IntegrityError):
        _insert(legacy, **overrides)
    assert _snapshot(legacy)[1][TABLE] == {}


def test_composite_key_keeps_independent_therapist_and_digest_settings(legacy):
    upgrade_database(legacy, TARGET)
    for admin_id in (909, 910):
        for index, kind in enumerate(("day", "week_plan", "week_result", "month_result")):
            _insert(legacy, admin_id=admin_id, kind=kind, enabled=index % 2,
                    minute=0 if index % 2 else 1439, weekday=0 if index % 2 else 6, month_day=index % 2)
    assert sum(_snapshot(legacy)[1][TABLE].values()) == 8
    before = _snapshot(legacy)
    with pytest.raises(IntegrityError):
        _insert(legacy)
    assert _snapshot(legacy) == before
