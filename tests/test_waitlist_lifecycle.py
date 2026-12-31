"""Waitlist privacy and scheduler coordination on temporary migrated SQLite.

Deletion is exercised at its repository boundary; this module does not bypass
or replace the separate backup and confirmation tests for operator workflows.
"""

import asyncio
from types import SimpleNamespace

import pytest
from scenario_support import _clone_scenario_database

from appointment_bot.client_admin import ClientAdminRepository, ClientDeletionBusyError
from appointment_bot.config import settings
from appointment_bot.database_models import (
    BlockedUser,
    Client,
    NotificationOutbox,
    WaitlistOffer,
    WaitlistSubscription,
)
from appointment_bot.notifications import NotificationService
from appointment_bot.repositories import ClientRepository
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import BookingService


def _seed_waitlist(db, chat_id):
    generation = f"{chat_id:032x}"
    with db.get_session() as session:
        session.add(WaitlistSubscription(
            chat_id=chat_id, generation=generation, weekdays_mask=127,
            start_minute=540, end_minute=1020, expires_at=1_900_000_000,
            last_alert_at=1_800_000_000,
        ))
        for label, offer_generation in [("current", generation), ("older", f"{chat_id + 1000:032x}")]:
            session.add(WaitlistOffer(
                notification_key=f"waitlist:{chat_id}:{label}", chat_id=chat_id,
                generation=offer_generation, event_id=f"synthetic-{chat_id}-{label}",
                start_iso="2030-01-01T10:00:00+03:00", end_iso="2030-01-01T11:00:00+03:00",
            ))
        session.commit()
    notifications = NotificationService(db)
    for label in ("current", "older"):
        notifications.enqueue(
            f"waitlist:{chat_id}:{label}", chat_id, f"Synthetic {label} offer",
            subject_id=chat_id,
        )
    notifications.enqueue(
        f"booking:admin:{chat_id}", settings.NOTIFY_USER_ID, "Synthetic subject notice",
        subject_id=chat_id,
    )


@pytest.fixture
def waitlist_db(tmp_path, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "waitlist-lifecycle.sqlite3")
    try:
        with db.get_session() as session:
            session.add_all([
                Client(chat_id=101, name="Synthetic One"),
                Client(chat_id=202, name="Synthetic Two"),
                # A block has an independent lifetime, even without a profile.
                *[BlockedUser(chat_id=chat_id, blocked_by=settings.ADMIN_IDS[0])
                  for chat_id in (101, 202, 303)],
            ])
            session.commit()
        for chat_id in (101, 202):
            _seed_waitlist(db, chat_id)
        yield db
    finally:
        db.engine.dispose()


def _record(row):
    return None if row is None else {
        column.name: getattr(row, column.name) for column in row.__table__.columns
    }


def _client_state(db, chat_id):
    with db.get_session() as session:
        return {
            "profile": _record(session.get(Client, chat_id)),
            "subscription": _record(session.get(WaitlistSubscription, chat_id)),
            "block": _record(session.get(BlockedUser, chat_id)),
            "offers": [_record(row) for row in session.query(WaitlistOffer).filter_by(
                chat_id=chat_id,
            ).order_by(WaitlistOffer.notification_key).all()],
            "outbox": [_record(row) for row in session.query(NotificationOutbox).filter(
                (NotificationOutbox.subject_id == chat_id) | (NotificationOutbox.recipient_id == chat_id),
            ).order_by(NotificationOutbox.key).all()],
        }


@pytest.mark.parametrize("deletion", ["self", "targeted-admin"])
def test_targeted_profile_delete_purges_all_waitlist_generations_and_preserves_others(waitlist_db, deletion):
    db = waitlist_db
    deleted_before = _client_state(db, 101)
    other_before = _client_state(db, 202)
    independent_before = _client_state(db, 303)
    assert len(deleted_before["offers"]) == 2
    assert len(deleted_before["outbox"]) == 3

    if deletion == "self":
        with db.get_session() as session:
            assert ClientRepository(session).delete_all_user_data(101)
    else:
        with db.get_session() as session:
            snapshot = ClientAdminRepository(session).snapshot(101)
        with db.get_session() as session:
            assert ClientAdminRepository(session).delete_confirmed(snapshot) == (101,)

    assert _client_state(db, 101) == {
        "profile": None, "subscription": None, "offers": [], "outbox": [],
        "block": deleted_before["block"],
    }
    assert _client_state(db, 202) == other_before
    assert _client_state(db, 303) == independent_before


def test_admin_delete_all_purges_orphan_waitlist_rows_but_keeps_independent_blocks(waitlist_db):
    db = waitlist_db
    # Old interrupted cleanup may leave waitlist data for a missing profile.
    _seed_waitlist(db, 303)
    with db.get_session() as session:
        before_blocks = [_record(row) for row in session.query(BlockedUser).order_by(BlockedUser.chat_id).all()]
        snapshot = ClientAdminRepository(session).snapshot()
    with db.get_session() as session:
        assert ClientAdminRepository(session).delete_confirmed(snapshot) == (101, 202)

    with db.get_session() as session:
        for model in (Client, WaitlistSubscription, WaitlistOffer, NotificationOutbox):
            assert session.query(model).count() == 0
        assert [_record(row) for row in session.query(BlockedUser).order_by(BlockedUser.chat_id).all()] == before_blocks


@pytest.mark.asyncio
async def test_waitlist_scan_prevents_profile_deletion_until_scan_finishes(waitlist_db):
    started, release = asyncio.Event(), asyncio.Event()

    async def scan():
        started.set()
        await release.wait()

    scheduler = SchedulerService(
        waitlist_db, BookingService(), waitlist=SimpleNamespace(scan=scan),
    )
    before = _client_state(waitlist_db, 101)
    task = asyncio.create_task(scheduler.scan_waitlist(SimpleNamespace()))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        # The coordination guard must refuse before backup or destructive code;
        # no backup service or confirmation snapshot is needed for this refusal.
        with pytest.raises(ClientDeletionBusyError):
            await scheduler.delete_client_profiles(None, None)
        assert _client_state(waitlist_db, 101) == before
    finally:
        release.set()
        await task
    assert scheduler._active_client_operations == 0
