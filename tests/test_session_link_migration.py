"""Session invitations and lifetime markers migrate atomically, without secrets."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from test_therapist_absence_migration_atomicity import _assert_legacy_preserved, _fail_at, _snapshot


BASE = "0011_therapist_workspace"
TARGET = "0012_client_session_links"
TABLES = {"client_session_links", "client_booking_state"}


@pytest.fixture
def legacy(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'links.sqlite3').as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (101, 'Synthetic legacy'), (202, 'Synthetic legacy two')")
        connection.exec_driver_sql("INSERT INTO recurring_bookings (chat_id, day_of_week, time) VALUES (101, 2, '12:00')")
        connection.exec_driver_sql("INSERT INTO pending_reschedules (chat_id, payload) VALUES (101, '{\"synthetic\":true}')")
        connection.exec_driver_sql("INSERT INTO appointment_activity (key, chat_id, action, created_at) VALUES ('synthetic-old', 101, 'booked', 1)")
    yield engine
    engine.dispose()


def downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def empty_feature_tables(engine):
    # All rows are synthetic fixtures. Actual downgrade must never erase them.
    with engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM client_booking_state")


def test_backfill_preserves_legacy_data_and_new_clients_are_unmarked(legacy):
    before = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, before)
    assert TABLES <= set(inspect(legacy).get_table_names())
    with legacy.begin() as connection:
        rows = connection.exec_driver_sql("SELECT chat_id, first_operation, setup_token, created_at FROM client_booking_state ORDER BY chat_id").all()
        assert [tuple(row[:3]) for row in rows] == [(101, None, None), (202, None, None)]
        assert all(row[3] > 0 for row in rows)
        assert connection.exec_driver_sql("SELECT count(*) FROM client_session_links").scalar_one() == 0
        connection.exec_driver_sql("INSERT INTO clients (chat_id, name) VALUES (303, 'Synthetic new')")
    completed = _snapshot(legacy)
    assert upgrade_database(legacy, TARGET) == TARGET
    assert _snapshot(legacy) == completed
    with legacy.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM client_booking_state WHERE chat_id=303").scalar_one() == 0


UPGRADE_POINTS = [("after", statement) for statement in (
    "CREATE TABLE client_session_links", "CREATE TABLE client_booking_state", "INSERT INTO client_booking_state",
)] + [("before", "UPDATE alembic_version"), ("after", "UPDATE alembic_version")]


@pytest.mark.parametrize("point", UPGRADE_POINTS)
def test_upgrade_failure_rolls_back_ddl_backfill_and_revision_and_can_retry(legacy, point):
    before = _snapshot(legacy)
    with _fail_at(legacy, point, TARGET):
        upgrade_database(legacy, TARGET)
    assert current_revision(legacy) == BASE
    assert _snapshot(legacy) == before
    assert upgrade_database(legacy, TARGET) == TARGET
    _assert_legacy_preserved(legacy, before)
    assert TABLES <= set(inspect(legacy).get_table_names())


@pytest.mark.parametrize("point", [("after", "DROP TABLE client_booking_state"),
                                   ("after", "DROP TABLE client_session_links"),
                                   ("before", "UPDATE alembic_version"),
                                   ("after", "UPDATE alembic_version")])
def test_empty_downgrade_failure_restores_tables_and_revision(legacy, point):
    old = _snapshot(legacy)
    upgrade_database(legacy, TARGET)
    empty_feature_tables(legacy)
    before = _snapshot(legacy)
    with _fail_at(legacy, point, BASE):
        downgrade(legacy)
    assert current_revision(legacy) == TARGET
    assert _snapshot(legacy) == before
    downgrade(legacy)
    assert current_revision(legacy) == BASE
    assert _snapshot(legacy) == old


@pytest.mark.parametrize("feature", ["marker", "link", "removed-link-tombstone"])
def test_nonempty_downgrade_preserves_every_value(legacy, feature):
    upgrade_database(legacy, TARGET)
    if feature != "marker":
        empty_feature_tables(legacy)
        with legacy.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO client_session_links (chat_id, url, session_key, version, updated_at, updated_by) VALUES (?, ?, ?, ?, ?, ?)",
                (101, "https://example.invalid/synthetic" if feature == "link" else None,
                 "synthetic-key" if feature == "link" else None, "1" * 32, 1, 909),
            )
    before = _snapshot(legacy)
    with pytest.raises(RuntimeError, match="Cannot downgrade"):
        downgrade(legacy)
    assert _snapshot(legacy) == before
    assert current_revision(legacy) == TARGET


@pytest.mark.parametrize("kind", ["setup_token", "session_key"])
def test_shortcut_tokens_are_unique_across_clients(legacy, kind):
    upgrade_database(legacy, TARGET)
    with legacy.begin() as connection:
        if kind == "setup_token":
            connection.exec_driver_sql("UPDATE client_booking_state SET setup_token=? WHERE chat_id=101", ("a" * 32,))
        else:
            connection.exec_driver_sql(
                "INSERT INTO client_session_links (chat_id, session_key, version, updated_at, updated_by) VALUES (101, ?, ?, 1, 909)",
                ("a" * 24, "b" * 32),
            )
    with pytest.raises(IntegrityError), legacy.begin() as connection:
        if kind == "setup_token":
            connection.exec_driver_sql("UPDATE client_booking_state SET setup_token=? WHERE chat_id=202", ("a" * 32,))
        else:
            connection.exec_driver_sql(
                "INSERT INTO client_session_links (chat_id, session_key, version, updated_at, updated_by) VALUES (202, ?, ?, 1, 909)",
                ("a" * 24, "c" * 32),
            )


def test_revision_does_not_commit_a_callers_open_transaction(legacy):
    before = _snapshot(legacy)
    with legacy.connect() as connection:
        transaction = connection.begin()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        command.upgrade(_make_config(connection), TARGET)
        assert connection.connection.driver_connection.in_transaction
        assert TABLES <= set(inspect(connection).get_table_names())
        transaction.rollback()
    assert _snapshot(legacy) == before
