"""SQL failures preserve rollback while hiding profile values and raw causes."""

import traceback
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy.exc import OperationalError

from appointment_bot.database import Database
from appointment_bot.database_models import Client
from appointment_bot.repositories import (
    ClientRepository, DatabaseOperationError, RecurringBookingRepository,
    RecurringBookingNoticeRepository, RecurringBookingSkipRepository, SentReminderRepository,
)


PRIVATE = "synthetic-private-value-must-not-leak"


def _failure():
    return OperationalError("INSERT INTO clients VALUES (:name)", {"name": PRIVATE}, RuntimeError(PRIVATE))


def _assert_private(caught, caplog):
    assert caught.value.__cause__ is None
    assert PRIVATE not in caplog.text
    assert PRIVATE not in "".join(traceback.format_exception(caught.value))
    assert "OperationalError" in caplog.text


@pytest.mark.parametrize("repo_type,method,args,point", [
    (ClientRepository, "get_by_id", (101,), "query"),
    (ClientRepository, "save", (SimpleNamespace(chat_id=101, next_booking_since=1),), "commit"),
    (ClientRepository, "delete_all_user_data", (101,), "get"),
    (ClientRepository, "get_all_chat_ids", (), "query"),
    (ClientRepository, "get_clients_page", (0, 10), "query"),
    (ClientRepository, "get_users_with_reminders", (), "query"),
    (RecurringBookingRepository, "get_all", (), "query"),
    (RecurringBookingRepository, "get_candidates", (), "query"),
    (RecurringBookingRepository, "get_by_chat_id", (101,), "query"),
    (RecurringBookingRepository, "create_or_update", (101, 0, "10:00"), "query"),
    (RecurringBookingRepository, "delete_orphans", (), "query"),
    (RecurringBookingRepository, "delete_by_chat_id", (101,), "query"),
    (RecurringBookingSkipRepository, "mark_skipped", (7, "2030-01-01"), "query"),
    (RecurringBookingSkipRepository, "get_dates", (7, "2030-01-01", "2030-02-01"), "query"),
    (RecurringBookingSkipRepository, "is_skipped", (7, "2030-01-01"), "query"),
    (SentReminderRepository, "was_sent", ("event", 101, .25), "query"),
    (SentReminderRepository, "get_sent_keys", (["event"],), "query"),
    (SentReminderRepository, "mark_sent", ("event", 101, .25), "execute"),
    (SentReminderRepository, "delete_by_chat_id", (101,), "query"),
    (RecurringBookingNoticeRepository, "was_notified", (7, "2030-01-01"), "query"),
    (RecurringBookingNoticeRepository, "mark_notified", (7, "2030-01-01", "busy"), "commit"),
])
def test_repository_errors_have_no_private_log_or_traceback(repo_type, method, args, point, caplog):
    session = Mock()
    session.get.return_value = None
    if method == "save":
        # The save transaction now also creates the history import boundary.
        # Keep the profile lookup realistic while injecting the commit failure.
        session.get.side_effect = lambda model, key: args[0] if model is Client else None
    getattr(session, point).side_effect = _failure()
    with pytest.raises(DatabaseOperationError) as caught:
        getattr(repo_type(session), method)(*args)
    _assert_private(caught, caplog)


def test_real_duplicate_profile_failure_rolls_back_and_does_not_log_values(caplog):
    db = Database("sqlite:///:memory:")
    db.migrate()
    assert db.engine.hide_parameters is True
    try:
        with db.get_session() as session:
            ClientRepository(session).save(Client(chat_id=101, name="Original"))
            with pytest.raises(DatabaseOperationError) as caught:
                ClientRepository(session).save(Client(chat_id=101, name=PRIVATE, telegram_contact=PRIVATE))
            assert session.get(Client, 101).name == "Original"
            assert session.is_active
        assert PRIVATE not in caplog.text
        assert PRIVATE not in "".join(traceback.format_exception(caught.value))
        assert "IntegrityError" in caplog.text
    finally:
        db.engine.dispose()


def test_failed_save_does_not_access_expired_client_attributes(caplog):
    class ExpiredProfile:
        @property
        def chat_id(self):
            pytest.fail("Reading expired ORM attributes would mask the original error")

    session = Mock()
    session.flush.side_effect = _failure()
    with pytest.raises(DatabaseOperationError) as caught:
        ClientRepository(session).save(ExpiredProfile())
    session.rollback.assert_called_once()
    _assert_private(caught, caplog)


@pytest.mark.parametrize("operation", ["engine", "migration"])
def test_database_facade_hides_sql_failure(mocker, caplog, operation):
    if operation == "engine":
        mocker.patch("appointment_bot.database.create_engine", side_effect=_failure())
        with pytest.raises(DatabaseOperationError) as caught:
            Database("sqlite:///:memory:")
    else:
        db = Database("sqlite:///:memory:")
        mocker.patch("appointment_bot.migrations.upgrade_database", side_effect=_failure())
        try:
            with pytest.raises(DatabaseOperationError) as caught:
                db.migrate()
        finally:
            db.engine.dispose()
    _assert_private(caught, caplog)


@pytest.mark.parametrize("operation", ["client_admin", "broadcast", "client_stats", "therapist_stats", "digest_read", "digest_write"])
def test_other_sql_wrappers_do_not_propagate_private_causes(operation):
    from appointment_bot.client_admin import ClientAdminRepository
    from appointment_bot.broadcast_repository import BroadcastRepository
    from appointment_bot.statistics import client_snapshot, therapist_snapshot
    from appointment_bot.therapist_digests import TherapistDigestService

    session = MagicMock()
    session.__enter__.return_value = session
    for method in ("query", "execute", "scalars", "add", "connection"):
        getattr(session, method).side_effect = _failure()
    db = SimpleNamespace(get_session=lambda: session)
    with pytest.raises(DatabaseOperationError) as caught:
        if operation == "client_admin":
            ClientAdminRepository(session).snapshot(101)
        elif operation == "broadcast":
            BroadcastRepository(session).create(1001, "synthetic", [101])
        elif operation == "client_stats":
            client_snapshot(db, 101)
        elif operation == "therapist_stats":
            therapist_snapshot(db)
        elif operation == "digest_read":
            TherapistDigestService(db, Mock()).list_preferences(1001)
        else:
            TherapistDigestService(db, Mock()).update_preference(
                1001, "day", enabled=False, minute=540, weekday=0, month_day=0, expected_version=None,
            )
    assert caught.value.__cause__ is None
    assert PRIVATE not in "".join(traceback.format_exception(caught.value))
