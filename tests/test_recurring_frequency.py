"""Cadence math and persistence checks; no real Calendar or Telegram writes."""

import datetime as dt
from types import SimpleNamespace

import pytest

from appointment_bot.database import Database
from appointment_bot.database_models import (
    Client, RecurringBookingNotice, RecurringBookingSkip, RecurringPause,
)
from appointment_bot.recurrence import (
    format_schedule, iter_occurrences, matches_occurrence, rule_from_snapshot,
    rule_snapshot, schedule_signature,
)
from appointment_bot.repositories import RecurringBookingCandidate, RecurringBookingRepository


def rule(**changes):
    return {"id": 7, "day_of_week": 0, "time": "10:00", **changes}


def dates(schedule, first, last):
    return [(day.isoformat(), time) for day, time in iter_occurrences(
        schedule, dt.date.fromisoformat(first), dt.date.fromisoformat(last),
    )]


def test_legacy_weekly_dict_and_detached_object_remain_compatible():
    schedule = rule()
    assert schedule_signature(schedule) == (0, "10:00")
    assert rule_snapshot(schedule) == (7, 0, "10:00")
    assert rule_snapshot(None) == ()
    assert rule_from_snapshot([7, 0, "10:00"]) == schedule
    assert dates(SimpleNamespace(**schedule), "2026-12-27", "2027-01-12") == [
        ("2026-12-28", "10:00"), ("2027-01-04", "10:00"), ("2027-01-11", "10:00"),
    ]
    assert RecurringBookingCandidate(7, 101, 0, "10:00", "Клиент", None).interval_weeks == 1


def test_fortnightly_keeps_phase_across_year_boundary_and_inclusive_limits():
    schedule = rule(interval_weeks=2, anchor_date="2026-12-28")
    assert dates(schedule, "2026-12-01", "2027-01-25") == [
        ("2026-12-28", "10:00"), ("2027-01-11", "10:00"), ("2027-01-25", "10:00"),
    ]
    assert dates(schedule, "2027-01-04", "2027-01-10") == []
    assert matches_occurrence(schedule, dt.date(2027, 1, 11), "10:00")
    assert not matches_occurrence(schedule, dt.date(2027, 1, 4), "10:00")
    assert not matches_occurrence(schedule, dt.date(2027, 1, 11), "11:00")


def test_fortnightly_handles_leap_day():
    schedule = rule(day_of_week=1, interval_weeks=2, anchor_date="2028-02-29")
    assert dates(schedule, "2028-02-20", "2028-03-14") == [
        ("2028-02-29", "10:00"), ("2028-03-14", "10:00"),
    ]


def test_two_weekly_slots_are_sorted_and_do_not_start_before_primary_anchor():
    schedule = rule(day_of_week=4, anchor_date="2026-09-11", second_day_of_week=0, second_time="18:00")
    assert dates(schedule, "2026-09-01", "2026-09-21") == [
        ("2026-09-11", "10:00"), ("2026-09-14", "18:00"),
        ("2026-09-18", "10:00"), ("2026-09-21", "18:00"),
    ]
    assert matches_occurrence(schedule, dt.date(2026, 9, 14), "18:00")
    assert not matches_occurrence(schedule, dt.date(2026, 9, 7), "18:00")


def test_empty_ranges_and_date_max_do_not_overflow():
    assert dates(rule(), "2026-09-10", "2026-09-09") == []
    assert list(iter_occurrences(rule(day_of_week=dt.date.max.weekday()), dt.date.max, dt.date.max)) == [
        (dt.date.max, "10:00"),
    ]


@pytest.mark.parametrize("changes", [
    {"day_of_week": True}, {"day_of_week": "1"}, {"day_of_week": -1}, {"day_of_week": 7},
    {"time": "9:00"}, {"time": "24:00"}, {"time": "10:60"}, {"time": "10:00\n"},
    {"time": "１０:００"}, {"time": None}, {"interval_weeks": True}, {"interval_weeks": "2"},
    {"interval_weeks": 0}, {"interval_weeks": 3}, {"interval_weeks": None}, {"interval_weeks": 2},
    {"anchor_date": "2026-09-08"}, {"anchor_date": "20260907"}, {"anchor_date": "2026-02-30"},
    {"anchor_date": dt.date(2026, 9, 7)},
    {"anchor_date": "2026-09-07", "second_day_of_week": 0, "second_time": "11:00"},
    {"anchor_date": "2026-09-07", "second_day_of_week": 2},
    {"anchor_date": "2026-09-07", "second_time": "11:00"},
    {"anchor_date": "2026-09-07", "second_day_of_week": True, "second_time": "11:00"},
    {"anchor_date": "2026-09-07", "second_day_of_week": 2, "second_time": "9:00"},
    {"anchor_date": "2026-09-07", "interval_weeks": 2, "second_day_of_week": 2, "second_time": "11:00"},
    {"second_day_of_week": 2, "second_time": "11:00"},
])
def test_invalid_schedules_are_rejected(changes):
    with pytest.raises(ValueError):
        schedule_signature(rule(**changes))


def test_snapshot_covers_cadence_anchor_and_second_slot():
    schedules = [
        rule(), rule(anchor_date="2026-09-07"),
        rule(interval_weeks=2, anchor_date="2026-09-07"),
        rule(interval_weeks=2, anchor_date="2026-09-14"),
        rule(anchor_date="2026-09-07", second_day_of_week=2, second_time="11:00"),
        rule(anchor_date="2026-09-07", second_day_of_week=2, second_time="12:00"),
        rule(anchor_date="2026-09-07", second_day_of_week=3, second_time="12:00"),
    ]
    snapshots = {rule_snapshot(schedule) for schedule in schedules}
    assert len(snapshots) == len(schedules)
    for snapshot in snapshots:
        assert rule_snapshot(rule_from_snapshot(list(snapshot))) == snapshot
    with pytest.raises(ValueError):
        rule_from_snapshot((7, 0, "10:00", 2))


def test_format_describes_every_slot_and_fortnightly_phase():
    assert format_schedule(rule()) == "Раз в неделю: Понедельник, 10:00"
    assert format_schedule(rule(interval_weeks=2, anchor_date="2026-09-07")) == (
        "Раз в две недели: Понедельник, 10:00 (с 07.09.2026)"
    )
    assert format_schedule(rule(anchor_date="2026-09-07", second_day_of_week=2, second_time="18:00")) == (
        "Два раза в неделю: Понедельник, 10:00 и Среда, 18:00"
    )


@pytest.fixture
def database():
    db = Database("sqlite:///:memory:")
    db.migrate()
    with db.get_session() as session:
        session.add(Client(chat_id=101, name="Тестовый клиент"))
        session.commit()
    yield db
    db.engine.dispose()


def test_repository_roundtrips_second_slot_and_keeps_one_rule(database):
    with database.get_session() as session:
        repo = RecurringBookingRepository(session)
        stored = repo.create_or_update(101, 0, "10:00")
        original_id = stored.id
        assert schedule_signature(stored) == (0, "10:00")
        repo.create_or_update(101, 0, "10:00", anchor_date="2026-09-07", second_day_of_week=2, second_time="18:00")
        candidate, = repo.get_candidates()
        assert candidate.id == original_id
        assert rule_snapshot(candidate) == (original_id, 0, "10:00", 1, "2026-09-07", 2, "18:00")
        assert len(repo.get_all()) == 1
        # An old caller still explicitly means the historical weekly schedule.
        assert schedule_signature(repo.create_or_update(101, 0, "10:00")) == (0, "10:00")


def test_frequency_change_clears_suppression_but_unchanged_rule_preserves_it(database):
    with database.get_session() as session:
        repo = RecurringBookingRepository(session)
        stored = repo.create_or_update(101, 0, "10:00", interval_weeks=2, anchor_date="2026-09-07")
        session.add_all([
            RecurringBookingNotice(subscription_id=stored.id, target_date="2026-09-07", reason="busy"),
            RecurringBookingSkip(subscription_id=stored.id, target_date="2026-09-21"),
            RecurringPause(chat_id=101, rule_id=stored.id, rule_day=0, rule_time="10:00",
                           from_on="2026-09-07", resume_on="2026-10-01", operation="test",
                           phase="settled", payload="{}"),
        ])
        session.commit()
        repo.create_or_update(101, 0, "10:00", interval_weeks=2, anchor_date="2026-09-07")
        assert session.query(RecurringBookingSkip).count() == 1
        assert session.query(RecurringPause).count() == 1
        repo.create_or_update(101, 0, "10:00", interval_weeks=2, anchor_date="2026-09-14")
        assert session.query(RecurringBookingNotice).count() == 0
        assert session.query(RecurringBookingSkip).count() == 0
        assert session.query(RecurringPause).count() == 0


def test_invalid_repository_update_leaves_existing_rule_unchanged(database):
    with database.get_session() as session:
        repo = RecurringBookingRepository(session)
        original = rule_snapshot(repo.create_or_update(101, 0, "10:00"))
        with pytest.raises(ValueError):
            repo.create_or_update(101, 0, "10:00", interval_weeks=2)
        assert rule_snapshot(repo.get_by_chat_id(101)) == original
