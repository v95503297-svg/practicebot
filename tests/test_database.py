import pytest

from appointment_bot.database import (
    Client,
    ClientRepository,
    Database,
    DatabaseOperationError,
    RecurringBooking,
    RecurringBookingNoticeRepository,
    RecurringBookingRepository,
    RecurringBookingSkipRepository,
    SentReminderRepository,
)


def make_database() -> Database:
    db = Database("sqlite:///:memory:")
    db.init_models()
    return db


def test_recurring_booking_is_unique_per_user():
    db = make_database()
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=123, name="Клиент"))
        repo = RecurringBookingRepository(session)
        repo.create_or_update(123, 1, "10:00")
        repo.create_or_update(123, 2, "11:00")

        subscriptions = repo.get_all()
        assert len(subscriptions) == 1
        assert subscriptions[0].day_of_week == 2
        assert subscriptions[0].time == "11:00"
    finally:
        session.close()


def test_all_user_data_is_deleted_in_one_operation():
    db = make_database()
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=123, name="Клиент"))
        RecurringBookingRepository(session).create_or_update(123, 1, "10:00")
        SentReminderRepository(session).mark_sent("event-1", 123, 3)

        assert ClientRepository(session).delete_all_user_data(123) is True
        assert ClientRepository(session).get_by_id(123) is None
        assert RecurringBookingRepository(session).get_by_chat_id(123) is None
        assert SentReminderRepository(session).was_sent("event-1", 123, 3) is False
    finally:
        session.close()


def test_recurring_booking_deletion_removes_related_notices():
    db = make_database()
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=456, name="Клиент"))
        subscription = RecurringBookingRepository(session).create_or_update(
            456,
            2,
            "11:00",
        )
        subscription_id = subscription.id
        notice_repo = RecurringBookingNoticeRepository(session)
        skip_repo = RecurringBookingSkipRepository(session)
        notice_repo.mark_notified(subscription_id, "2030-01-02", "слот занят")
        skip_repo.mark_skipped(subscription_id, "2030-01-09")

        assert RecurringBookingRepository(session).delete_by_chat_id(456) is True
        assert notice_repo.was_notified(subscription_id, "2030-01-02") is False
        assert skip_repo.is_skipped(subscription_id, "2030-01-09") is False
    finally:
        session.close()


def test_recurring_rule_change_clears_old_skips():
    db = make_database()
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=789, name="Клиент"))
        repo = RecurringBookingRepository(session)
        subscription = repo.create_or_update(789, 2, "11:00")
        skip_repo = RecurringBookingSkipRepository(session)
        skip_repo.mark_skipped(subscription.id, "2030-01-09")

        repo.create_or_update(789, 3, "12:00")

        assert skip_repo.is_skipped(subscription.id, "2030-01-09") is False
    finally:
        session.close()


def test_recurring_rule_requires_existing_client():
    db = make_database()
    session = db.get_session()
    try:
        with pytest.raises(DatabaseOperationError):
            RecurringBookingRepository(session).create_or_update(999, 1, "10:00")
        assert RecurringBookingRepository(session).get_by_chat_id(999) is None
    finally:
        session.close()


def test_delete_by_id_removes_all_dependent_user_data():
    db = make_database()
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=321, name="Клиент"))
        RecurringBookingRepository(session).create_or_update(321, 1, "10:00")
        SentReminderRepository(session).mark_sent("event-321", 321, 3)

        assert ClientRepository(session).delete_by_id(321) is True
        assert ClientRepository(session).get_by_id(321) is None
        assert RecurringBookingRepository(session).get_by_chat_id(321) is None
        assert SentReminderRepository(session).was_sent("event-321", 321, 3) is False
    finally:
        session.close()


def test_orphan_cleanup_removes_rule_notices_and_skips():
    db = make_database()
    session = db.get_session()
    try:
        orphan = RecurringBooking(chat_id=654321, day_of_week=2, time="11:00")
        session.add(orphan)
        session.commit()
        subscription_id = orphan.id
        notice_repo = RecurringBookingNoticeRepository(session)
        skip_repo = RecurringBookingSkipRepository(session)
        notice_repo.mark_notified(subscription_id, "2030-01-02", "слот занят")
        skip_repo.mark_skipped(subscription_id, "2030-01-09")

        removed = RecurringBookingRepository(session).delete_orphans()

        assert removed == [(subscription_id, 654321)]
        assert RecurringBookingRepository(session).get_by_chat_id(654321) is None
        assert notice_repo.was_notified(subscription_id, "2030-01-02") is False
        assert skip_repo.is_skipped(subscription_id, "2030-01-09") is False
    finally:
        session.close()
