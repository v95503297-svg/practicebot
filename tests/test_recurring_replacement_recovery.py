"""Rule replacements survive Calendar/SQLite faults using synthetic state only."""

import asyncio
import datetime as dt
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from scenario_support import seed_completed_meeting
from sqlalchemy.exc import SQLAlchemyError

from appointment_bot import google_calendar_services as calendar
from appointment_bot import recurring_replacement
from appointment_bot.database import Database
from appointment_bot.database_models import AppointmentActivity, NotificationOutbox, PendingRecurringOperation, RecurringBookingSkip
from appointment_bot.notifications import NotificationService
from appointment_bot.recurrence import rule_snapshot
from appointment_bot.recurring_replacement import RecurringRuleReplacementService
from appointment_bot.repositories import DatabaseOperationError, RecurringBookingRepository
from appointment_bot.rescheduling import owned, private
from appointment_bot.services import BookingLimitReachedError, BookingService


async def seed(scenario, *, old_count=2, manual_count=1):
    seed_completed_meeting(scenario)
    first = scenario.calendar.today + dt.timedelta(days=2)
    with scenario.db.get_session() as session:
        previous = rule_snapshot(RecurringBookingRepository(session).create_or_update(101, first.weekday(), "12:00"))
    for index in range(old_count):
        event = scenario.calendar.add_slot(f"old-{index}", days=2 + index * 7)
        await scenario.booking.book_appointment(
            101, "Synthetic", None, scenario.calendar.slot(event), recurring_subscription_id=previous[0],
        )
    for index in range(manual_count):
        event = scenario.calendar.add_slot(f"manual-{index}", days=4 + index)
        await scenario.booking.book_appointment(101, "Synthetic", None, scenario.calendar.slot(event))
    new = scenario.calendar.add_slot("new", days=3, hour=13)
    scenario.calendar.writes.clear()
    return previous, {
        "chat_id": 101, "day_of_week": (first + dt.timedelta(days=1)).weekday(), "time": "13:00",
        "user_name": "Synthetic", "telegram_contact": None, "slot_info": scenario.calendar.slot(new),
        "expected_rule": previous,
    }


def current_rule(db):
    with db.get_session() as session:
        return rule_snapshot(RecurringBookingRepository(session).get_by_chat_id(101))


def service(scenario):
    return RecurringRuleReplacementService(scenario.db, scenario.booking)


@pytest.mark.asyncio
async def test_replacement_at_limit_claims_first_preserves_manual_and_commits_rule_before_release(booking_scenario):
    scenario = booking_scenario
    previous, arguments = await seed(scenario, old_count=3)
    replacement = service(scenario)
    with scenario.db.get_session() as session:
        session.add(RecurringBookingSkip(subscription_id=previous[0], target_date=(scenario.calendar.today + dt.timedelta(days=30)).isoformat()))
        session.commit()

    async def observe(event_id, body):
        if event_id == "new":
            assert current_rule(scenario.db) == previous
            assert all(owned(scenario.calendar.events[f"old-{index}"], 101) for index in range(3))
            assert replacement.pending(101)["phase"] == "claim"
        else:
            assert owned(scenario.calendar.events["new"], 101)
            assert current_rule(scenario.db) == (previous[0], arguments["day_of_week"], "13:00")
            assert replacement.pending(101)["phase"] == "release"

    scenario.calendar.before_write = observe
    result = await replacement.start(**arguments)

    assert result.status == "success"
    assert result.cancelled_old_appointments == 3
    assert [event_id for event_id, _ in scenario.calendar.writes] == ["new", "old-0", "old-1", "old-2"]
    assert owned(scenario.calendar.events["manual-0"], 101)
    assert private(scenario.calendar.events["new"])["booking_origin"] == "manual"
    assert replacement.pending(101) is None
    with scenario.db.get_session() as session:
        assert session.query(RecurringBookingSkip).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("event_id", ["new", "old-0", "old-1"])
@pytest.mark.parametrize("point", ["before", "after"])
async def test_uncertain_each_write_recovers_once_after_database_reopen(booking_scenario, monkeypatch, event_id, point):
    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    original_update = calendar.update_event
    failure = True

    async def uncertain(selected, *args, **kwargs):
        nonlocal failure
        if selected == event_id and failure:
            failure = False
            if point == "after":
                await original_update(selected, *args, **kwargs)
            raise calendar.CalendarWriteUncertainError("Synthetic transport failure")
        return await original_update(selected, *args, **kwargs)

    monkeypatch.setattr(calendar, "update_event", uncertain)
    result = await service(scenario).start(**arguments)
    assert result.status == "pending"
    if event_id == "new":
        assert current_rule(scenario.db) == previous
        assert owned(scenario.calendar.events["old-0"], 101)
        assert owned(scenario.calendar.events["old-1"], 101)
    reopened = Database(str(scenario.db.engine.url))
    try:
        recovered = RecurringRuleReplacementService(reopened, BookingService(db=reopened))
        assert (await recovered.resume(101)).status == "success"
        assert await recovered.resume(101) is None
        assert [selected for selected, _ in scenario.calendar.writes] == ["new", "old-0", "old-1"]
        assert owned(scenario.calendar.events["manual-0"], 101)
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("event_id", ["new", "old-0", "old-1"])
async def test_process_interruption_after_put_recovers_without_second_put(booking_scenario, event_id):
    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    scenario.calendar.interrupt_after_write_id = event_id
    with pytest.raises(asyncio.CancelledError):
        await service(scenario).start(**arguments)
    if event_id == "new":
        assert current_rule(scenario.db) == previous
    assert service(scenario).pending(101) is not None
    assert (await service(scenario).resume(101)).status == "success"
    assert [selected for selected, _ in scenario.calendar.writes] == ["new", "old-0", "old-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["_commit_rule", "_finish"])
async def test_database_failure_after_calendar_write_keeps_recoverable_intent(booking_scenario, monkeypatch, step):
    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    replacement = service(scenario)

    def fail(*args):
        raise SQLAlchemyError("Synthetic database failure")

    monkeypatch.setattr(replacement, step, fail)
    assert (await replacement.start(**arguments)).status == "pending"
    if step == "_commit_rule":
        assert current_rule(scenario.db) == previous
        assert [selected for selected, _ in scenario.calendar.writes] == ["new"]
    assert replacement.pending(101)
    assert (await service(scenario).resume(101)).status == "success"
    assert [selected for selected, _ in scenario.calendar.writes] == ["new", "old-0", "old-1"]


@pytest.mark.asyncio
async def test_failed_intent_commit_never_mutates_calendar_or_rule(booking_scenario, monkeypatch):
    from sqlalchemy.orm import Session

    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    original_commit = Session.commit

    def fail(self):
        raise SQLAlchemyError("Synthetic commit failure")

    monkeypatch.setattr(Session, "commit", fail)
    with pytest.raises(SQLAlchemyError):
        await service(scenario).start(**arguments)
    monkeypatch.setattr(Session, "commit", original_commit)
    assert current_rule(scenario.db) == previous
    assert not scenario.calendar.writes
    assert service(scenario).pending(101) is None


@pytest.mark.asyncio
async def test_rule_and_skip_changes_rollback_when_release_phase_commit_fails(booking_scenario, monkeypatch):
    from sqlalchemy.orm import Session

    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    skipped = (scenario.calendar.today + dt.timedelta(days=30)).isoformat()
    with scenario.db.get_session() as session:
        session.add(RecurringBookingSkip(subscription_id=previous[0], target_date=skipped))
        session.commit()
    original_commit = Session.commit
    failed = False

    def fail_phase_commit(self):
        nonlocal failed
        if not failed and any(isinstance(row, PendingRecurringOperation)
                              and json.loads(row.payload)["phase"] == "release" for row in self.dirty):
            failed = True
            raise SQLAlchemyError("Synthetic rule transaction failure")
        return original_commit(self)

    monkeypatch.setattr(Session, "commit", fail_phase_commit)
    assert (await service(scenario).start(**arguments)).status == "pending"
    assert failed
    assert current_rule(scenario.db) == previous
    assert service(scenario).pending(101)["phase"] == "claim"
    with scenario.db.get_session() as session:
        assert session.get(RecurringBookingSkip, (previous[0], skipped)) is not None
    assert [selected for selected, _ in scenario.calendar.writes] == ["new"]
    assert (await service(scenario).resume(101)).status == "success"
    assert [selected for selected, _ in scenario.calendar.writes] == ["new", "old-0", "old-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["invalid_json", "wrong_client", "wrong_source_owner", "wrong_release_marker",
                                        "foreign_released_id", "duplicate_released_id"])
async def test_malformed_or_cross_client_journal_never_mutates_calendar(booking_scenario, corruption):
    scenario = booking_scenario
    _, arguments = await seed(scenario)
    scenario.calendar.interrupt_after_write_id = "new"
    with pytest.raises(asyncio.CancelledError):
        await service(scenario).start(**arguments)
    with scenario.db.get_session() as session:
        row = session.get(PendingRecurringOperation, 101)
        payload = json.loads(row.payload)
        if corruption == "wrong_client":
            payload["chat_id"] = 202
        elif corruption == "wrong_source_owner":
            payload["sources"][0]["event"]["extendedProperties"]["private"]["telegram_chat_id"] = "202"
        elif corruption == "wrong_release_marker":
            payload["sources"][0]["released"]["extendedProperties"]["private"] = {}
        elif corruption == "foreign_released_id":
            payload["released_ids"] = ["unrelated"]
        elif corruption == "duplicate_released_id":
            payload["released_ids"] = ["old-0", "old-0"]
        row.payload = "{" if corruption == "invalid_json" else json.dumps(payload)
        session.commit()
    with pytest.raises(DatabaseOperationError):
        await service(scenario).resume(101)
    assert [selected for selected, _ in scenario.calendar.writes] == ["new"]
    assert owned(scenario.calendar.events["old-0"], 101)
    assert owned(scenario.calendar.events["old-1"], 101)


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", [
    "missing_claimed_fingerprint", "malformed_claimed_fingerprint", "slot_etag", "slot_start", "slot_end",
    "target_etag", "source_id", "source_etag", "subscription_id", "extra_rule_field", "source_count",
    "released_count", "missing_contact", "invalid_reserved", "missing_user_name", "invalid_schedule_changed",
])
async def test_invalid_release_journal_is_rejected_before_calendar_read(booking_scenario, corruption):
    scenario = booking_scenario
    _, arguments = await seed(scenario)
    scenario.calendar.interrupt_after_write_id = "old-0"
    with pytest.raises(asyncio.CancelledError):
        await service(scenario).start(**arguments)
    with scenario.db.get_session() as session:
        row = session.get(PendingRecurringOperation, 101)
        payload = json.loads(row.payload)
        assert payload["phase"] == "release"
        if corruption == "missing_claimed_fingerprint":
            del payload["claimed_fingerprint"]
        elif corruption == "malformed_claimed_fingerprint":
            payload["claimed_fingerprint"] = []
        elif corruption == "slot_etag":
            payload["slot"]["etag"] = '"different"'
        elif corruption == "slot_start":
            payload["slot"]["start_obj"] = payload["slot"]["end_obj"]
        elif corruption == "slot_end":
            del payload["slot"]["end_obj"]
        elif corruption == "target_etag":
            payload["target"]["etag"] = None
        elif corruption == "source_id":
            payload["sources"][0]["event"]["id"] = 123
        elif corruption == "source_etag":
            del payload["sources"][0]["event"]["etag"]
        elif corruption == "subscription_id":
            payload["subscription_id"] = False
        elif corruption == "extra_rule_field":
            payload["new_rule"]["unknown_argument"] = True
        elif corruption == "source_count":
            payload["sources"] = [payload["sources"][0]] * (recurring_replacement.MAX_REPLACEMENT_SOURCES + 1)
        elif corruption == "released_count":
            payload["released_ids"] = ["old-0"] * (recurring_replacement.MAX_REPLACEMENT_SOURCES + 1)
        elif corruption == "missing_contact":
            del payload["telegram_contact"]
        elif corruption == "invalid_reserved":
            payload["reserved_intervals"] = []
        elif corruption == "missing_user_name":
            del payload["user_name"]
        elif corruption == "invalid_schedule_changed":
            payload["schedule_changed"] = "yes"
        row.payload = json.dumps(payload)
        session.commit()
    requests_before = list(scenario.calendar.requests)
    writes_before = list(scenario.calendar.writes)
    with pytest.raises(DatabaseOperationError):
        await service(scenario).resume(101)
    assert scenario.calendar.requests == requests_before
    assert scenario.calendar.writes == writes_before
    assert owned(scenario.calendar.events["new"], 101)
    assert owned(scenario.calendar.events["old-1"], 101)


@pytest.mark.asyncio
async def test_durably_released_slot_can_be_rebooked_by_another_client_before_recovery(booking_scenario, monkeypatch):
    scenario = booking_scenario
    _, arguments = await seed(scenario)
    replacement = service(scenario)
    original_get = calendar.get_event
    interrupted = False

    async def stop_after_first_release(event_id):
        nonlocal interrupted
        if event_id == "old-1" and not interrupted:
            pending = replacement.pending(101)
            if pending and "old-0" in pending["released_ids"]:
                interrupted = True
                raise asyncio.CancelledError("Synthetic stop after persisted release")
        return await original_get(event_id)

    monkeypatch.setattr(calendar, "get_event", stop_after_first_release)
    with pytest.raises(asyncio.CancelledError):
        await replacement.start(**arguments)
    assert replacement.pending(101)["released_ids"] == ["old-0"]
    await scenario.booking.book_appointment(202, "Other synthetic", None, scenario.calendar.slot("old-0"))
    assert (await service(scenario).resume(101)).status == "success"
    assert owned(scenario.calendar.events["old-0"], 202)
    assert owned(scenario.calendar.events["new"], 101)
    assert [selected for selected, _ in scenario.calendar.writes] == ["new", "old-0", "old-0", "old-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("started", ["old-0", "new"])
async def test_started_meeting_during_claim_outage_requires_review_before_rule_commit(booking_scenario, monkeypatch, started):
    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    scenario.calendar.interrupt_after_write_id = "new"
    with pytest.raises(asyncio.CancelledError):
        await service(scenario).start(**arguments)
    future_now = dt.datetime.fromisoformat(scenario.calendar.events[started]["start"]["dateTime"]) + dt.timedelta(minutes=1)

    class FutureClock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return future_now.astimezone(tz) if tz else future_now.replace(tzinfo=None)

    monkeypatch.setattr(recurring_replacement, "dt", SimpleNamespace(datetime=FutureClock))
    assert (await service(scenario).resume(101)).status == "review"
    assert current_rule(scenario.db) == previous
    assert owned(scenario.calendar.events["old-0"], 101)
    assert owned(scenario.calendar.events["new"], 101)
    assert [selected for selected, _ in scenario.calendar.writes] == ["new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["target_before", "source_after_claim", "target_after_claim", "later_source_after_release",
                                    "target_after_last_release"])
async def test_external_edits_never_release_unverified_old_or_claimed_meetings(booking_scenario, monkeypatch, change):
    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    original_update = calendar.update_event
    altered = False

    async def edit(selected, *args, **kwargs):
        nonlocal altered
        if change == "target_before" and selected == "new" and not altered:
            scenario.calendar.events["new"]["etag"] = '"external"'
            altered = True
        result = await original_update(selected, *args, **kwargs)
        if not altered and ((selected == "new" and change.endswith("after_claim"))
                            or (selected == "old-0" and change == "later_source_after_release")
                            or (selected == "old-1" and change == "target_after_last_release")):
            affected = "new" if change in ("target_after_claim", "target_after_last_release") else "old-1"
            scenario.calendar.events[affected]["description"] = "Synthetic external edit"
            scenario.calendar.events[affected]["etag"] = '"external"'
            altered = True
        return result

    monkeypatch.setattr(calendar, "update_event", edit)
    result = await service(scenario).start(**arguments)
    if change == "target_before":
        assert result.status == "pending"
        assert (await service(scenario).resume(101)).status == "unchanged"
        assert current_rule(scenario.db) == previous
        assert not scenario.calendar.writes
    else:
        assert result.status == "review"
        writes = deepcopy(scenario.calendar.writes)
        assert (await service(scenario).resume(101)).status == "review"
        assert scenario.calendar.writes == writes
        assert owned(scenario.calendar.events["new"], 101)
    assert owned(scenario.calendar.events["old-1"], 101) == (change != "target_after_last_release")
    assert owned(scenario.calendar.events["manual-0"], 101)


@pytest.mark.asyncio
async def test_stale_primary_rejected_before_intent_and_old_release(booking_scenario):
    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    scenario.calendar.events["new"]["etag"] = '"external"'
    with pytest.raises(calendar.CalendarConflictError):
        await service(scenario).start(**arguments)
    assert not scenario.calendar.writes
    assert current_rule(scenario.db) == previous
    assert service(scenario).pending(101) is None


@pytest.mark.asyncio
async def test_twice_weekly_secondary_is_validated_but_only_primary_claimed(booking_scenario):
    scenario = booking_scenario
    previous, arguments = await seed(scenario)
    second = scenario.calendar.add_slot("secondary", days=5, hour=16)
    arguments.update(anchor_date=(scenario.calendar.today + dt.timedelta(days=3)).isoformat(),
                     second_day_of_week=(scenario.calendar.today + dt.timedelta(days=5)).weekday(),
                     second_time="16:00", second_slot_info=scenario.calendar.slot(second))
    stale = deepcopy(arguments)
    stale["second_slot_info"]["etag"] = '"stale"'
    with pytest.raises(calendar.CalendarConflictError):
        await service(scenario).start(**stale)
    assert not scenario.calendar.writes
    assert current_rule(scenario.db) == previous
    assert (await service(scenario).start(**arguments)).status == "success"
    assert not owned(scenario.calendar.events["secondary"], 101)
    assert len(current_rule(scenario.db)) == 7


@pytest.mark.asyncio
async def test_manual_booking_limit_cannot_be_bypassed_with_empty_old_set(booking_scenario):
    scenario = booking_scenario
    previous, arguments = await seed(scenario, old_count=0, manual_count=4)
    with pytest.raises(BookingLimitReachedError):
        await service(scenario).start(**arguments)
    assert not scenario.calendar.writes
    assert current_rule(scenario.db) == previous


@pytest.mark.asyncio
async def test_recovery_queues_success_history_once_and_preserves_first_booking_marker(booking_scenario, monkeypatch):
    scenario = booking_scenario
    _, arguments = await seed(scenario)
    with scenario.db.get_session() as session:
        initial_activity_count = session.query(AppointmentActivity).count()
    notifications = NotificationService(scenario.db)
    booking = BookingService(notifications, db=scenario.db)
    replacement = RecurringRuleReplacementService(scenario.db, booking)
    original_enqueue = replacement._enqueue
    fail = True

    def fail_client_once(*args):
        nonlocal fail
        if fail:
            fail = False
            original_enqueue(*args)
            raise SQLAlchemyError("Synthetic outbox transaction failure")
        return original_enqueue(*args)

    monkeypatch.setattr(replacement, "_enqueue", fail_client_once)
    assert (await replacement.start(**arguments)).status == "pending"
    with scenario.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 1
    result = await replacement.resume(101)
    assert result.status == "success"
    assert result.notification_key == booking.booking_client_notification_key(arguments["slot_info"])
    assert await replacement.resume(101) is None
    with scenario.db.get_session() as session:
        assert session.query(NotificationOutbox).count() == 3
        assert session.query(AppointmentActivity).count() == initial_activity_count + 3
        client_text = session.get(NotificationOutbox, result.notification_key).text
        assert client_text.startswith("✅ Регулярная запись настроена")
        from appointment_bot.booking_presentation import booking_timezone_label
        assert booking_timezone_label() in client_text
        summary = session.query(NotificationOutbox).filter(NotificationOutbox.key.like("recurringreplacement:%:success:admin")).one()
        assert summary.recipient_id == recurring_replacement.settings.NOTIFY_USER_ID and summary.subject_id == 101
        assert "Было:" in summary.text and "12:00" in summary.text
        assert "Стало:" in summary.text and "13:00" in summary.text
        assert "Отменено автоматических встреч прежнего расписания: 2." in summary.text
        assert "Разовые встречи бот не отменял." in summary.text
    assert [selected for selected, _ in scenario.calendar.writes] == ["new", "old-0", "old-1"]


@pytest.mark.asyncio
async def test_changed_rule_without_automatic_meetings_still_notifies_therapist(booking_scenario):
    scenario = booking_scenario
    _, arguments = await seed(scenario, old_count=0)
    notifications = NotificationService(scenario.db)
    replacement = RecurringRuleReplacementService(scenario.db, BookingService(notifications, db=scenario.db))
    assert (await replacement.start(**arguments)).status == "success"
    assert await replacement.resume(101) is None
    with scenario.db.get_session() as session:
        summary = session.query(NotificationOutbox).filter(NotificationOutbox.key.like("recurringreplacement:%:success:admin")).one()
        assert "Отменено автоматических встреч прежнего расписания: 0." in summary.text
        assert "12:00" in summary.text and "13:00" in summary.text
