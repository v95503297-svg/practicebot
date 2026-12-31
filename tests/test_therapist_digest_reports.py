"""Offline digest rendering: calendar boundaries, privacy and bounded delivery."""

import datetime as dt
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from appointment_bot import therapist_digest_reports as reports
from appointment_bot.config import settings
from appointment_bot.google_calendar_client import CalendarServiceError
from appointment_bot.therapist_schedule import midnight

MONDAY = dt.date(2030, 1, 7)
START = midnight(MONDAY)


def event(event_id="one", name="Тестовый клиент", *, start=START, hours=1, source="bot", **extra):
    return {
        "id": event_id,
        "summary": f"Клиент записан ({name})" if source == "bot" else f"📧 Alter: {name}",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + dt.timedelta(hours=hours)).isoformat()},
        **extra,
    }


@pytest.fixture
def calendar(monkeypatch):
    reader = AsyncMock(return_value=[])
    monkeypatch.setattr(reports, "list_events", reader)
    return reader


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["day", "week_plan", "week_result", "month_result"])
async def test_one_paginated_read_requests_only_minimal_fields(calendar, kind):
    end = START + dt.timedelta(days=1)
    await reports.render_digest(kind, START, end, START)
    calendar.assert_awaited_once_with({
        "timeMin": START.isoformat(), "timeMax": end.isoformat(),
        "singleEvents": True, "showDeleted": False, "orderBy": "startTime",
        "fields": "nextPageToken,items(id,summary,status,start,end)",
    }, operation="получение обзора сессий терапевта")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["day", "week_plan", "week_result", "month_result"])
async def test_configured_test_id_is_excluded_from_results_but_preserved_in_operational_plans(
        calendar, monkeypatch, kind):
    excluded_id = 2001
    monkeypatch.setattr(settings, "STATISTICS_EXCLUDED_CHAT_IDS", [excluded_id])
    def owned(event_id, name, owner, offset, source="bot"):
        return event(event_id, name, start=START + dt.timedelta(hours=offset), source=source,
                     extendedProperties={"private": {"telegram_chat_id": str(owner)}})
    calendar.return_value = [
        owned("test-original", "Общее имя", excluded_id, 1),
        owned("test-renamed", "Новое имя тестового клиента", excluded_id, 3),
        owned("same-name-real", "Общее имя", excluded_id + 1, 5),
        owned("ordinary-admin", "Обычный администратор", settings.ADMIN_IDS[0], 7),
        owned("alter", "Общее имя", excluded_id, 9, source="alter"),
    ]
    original = deepcopy(calendar.return_value)
    text = "\n".join(await reports.render_digest(
        kind, START, START + dt.timedelta(days=1), START + dt.timedelta(days=1),
    ))
    is_result = kind.endswith("result")
    assert f"Встреч: {3 if is_result else 5} · Бот: {2 if is_result else 4} · Alter: 1" in text
    if is_result:
        assert "Предположительно проведено: 3 · Отмечено пропусков: 0" in text
        assert "без двойного счёта пересечений): 3 ч 00 мин" in text
        assert ("Пн 07.01 · Встреч: 3" if kind == "week_result" else "07.01–07.01 · Встреч: 3") in text
    else:
        assert "Новое имя тестового клиента" in text and "Обычный администратор" in text
        assert "01:00–02:00 · Общее имя" in text and "05:00–06:00 · Общее имя" in text
        assert "Пн 07.01 · Встреч: 5" in text
    params = calendar.await_args.args[0]
    assert ("extendedProperties" in params["fields"]) == is_result
    assert "privateExtendedProperty" not in params
    assert "description" not in params["fields"] and "attendees" not in params["fields"]
    assert calendar.return_value == original


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["week_result", "month_result"])
async def test_result_exclusion_applies_to_attendance_workload_and_all_progress_totals(
        calendar, mocker, kind):
    from appointment_bot import attendance
    excluded_id = 2001
    mocker.patch.object(settings, "STATISTICS_EXCLUDED_CHAT_IDS", [excluded_id])
    now = START + dt.timedelta(hours=12)
    def owned(event_id, owner, offset, hours=1, source="bot"):
        return event(event_id, start=START + dt.timedelta(hours=offset), hours=hours, source=source,
                     extendedProperties={"private": {"telegram_chat_id": str(owner)}})
    calendar.return_value = [
        owned("test-held", excluded_id, 1), owned("test-missed", excluded_id, 3),
        owned("test-ongoing", excluded_id, 11.5), owned("test-future", excluded_id, 26),
        owned("real-held", excluded_id + 1, 6), owned("real-missed", excluded_id + 1, 8),
        owned("real-ongoing", excluded_id + 1, 12, hours=2),
        owned("ordinary-admin", settings.ADMIN_IDS[0], 15),
        owned("alter-held", excluded_id, 10, hours=0.5, source="alter"),
    ]
    original = deepcopy(calendar.return_value)
    lookup = mocker.patch.object(attendance, "marked_occurrences",
                               return_value=frozenset({"test-missed", "real-missed"}))
    db = object()
    text = "\n".join(await reports.render_digest(kind, START, START + dt.timedelta(days=7), now, db=db))
    lookup.assert_called_once_with(db, calendar.return_value, now=now)
    assert "Встреч: 5 · Бот: 4 · Alter: 1" in text
    assert "Предположительно проведено: 2 · Отмечено пропусков: 1" in text
    assert "Идут сейчас: 1 · Ещё впереди: 1" in text
    assert "без двойного счёта пересечений): 5 ч 30 мин" in text
    assert "Итоги предварительные" in text
    assert ("Пн 07.01 · Встреч: 5" if kind == "week_result" else "07.01–13.01 · Встреч: 5") in text
    assert calendar.return_value == original


def test_result_exclusion_does_not_remove_unlinked_or_malformed_same_name_events():
    excluded_ids = frozenset({2001})
    events = [event("unlinked"), event("malformed", extendedProperties={"private": [2001]}),
              event("same-name-real", extendedProperties={"private": {"telegram_chat_id": "2002"}})]
    sessions, skipped = reports._sessions(events, START, START + dt.timedelta(days=1),
                                         excluded_ids=excluded_ids)
    assert {item.event_id for item in sessions} == {"unlinked", "malformed", "same-name-real"}
    assert skipped == 0


@pytest.mark.asyncio
async def test_start_based_midnight_boundaries_and_timezone_conversion(calendar):
    end = START + dt.timedelta(days=1)
    calendar.return_value = [
        event("before", "Начался вчера", start=START - dt.timedelta(minutes=30)),
        event("first", "В полночь", start=START.astimezone(dt.timezone.utc)),
        event("last", "Поздняя встреча", start=end - dt.timedelta(minutes=30)),
        event("next", "Начался завтра", start=end),
    ]
    text = "\n".join(await reports.render_digest("day", START, end, START))
    assert "Встреч: 2 · Бот: 2 · Alter: 0" in text
    assert "Начался вчера" not in text and "Начался завтра" not in text
    assert "00:00–01:00 · В полночь" in text
    assert "23:30–00:30 (08.01) · Поздняя встреча" in text
    assert "МСК" in text


@pytest.mark.asyncio
async def test_utc_inputs_preserve_exact_instants_and_render_moscow_days(calendar):
    # UTC Monday 21:00 is already Tuesday in Moscow.
    start = dt.datetime(2030, 1, 7, 21, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(days=1)
    calendar.return_value = [event(start=start + dt.timedelta(hours=8))]
    text = "\n".join(await reports.render_digest("day", start, end, start))
    assert "Вт 08.01.2030" in text
    assert "08:00–09:00" in text
    assert calendar.await_args.args[0]["timeMin"] == "2030-01-08T00:00:00+03:00"


@pytest.mark.asyncio
async def test_week_plan_lists_every_day_sorted_and_deduplicated(calendar):
    second = event("alter", "Тест Alter (login_name) (онлайн, индивидуально)",
                   start=START + dt.timedelta(days=2, hours=12), source="alter")
    calendar.return_value = [second, event(start=START + dt.timedelta(hours=9)), second.copy()]
    text = "\n".join(await reports.render_digest("week_plan", START, START + dt.timedelta(days=7), START))
    assert "Встреч: 2 · Бот: 1 · Alter: 1" in text
    assert text.index("09:00–10:00") < text.index("12:00–13:00")
    assert text.count("Тест Alter [Alter]") == 1
    assert "login_name" not in text and "индивидуально" not in text
    assert text.count("Нет клиентских встреч") == 5
    for offset, weekday in enumerate(("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")):
        assert f"{weekday} {(MONDAY + dt.timedelta(days=offset)):%d.%m} · Встреч:" in text
    assert "свободен" not in text.lower()  # Personal calendar events are not shown.


@pytest.mark.asyncio
async def test_malformed_recognized_rows_warn_instead_of_false_empty(calendar):
    bad = event("malformed")
    bad["start"] = {"dateTime": "not-a-date"}
    calendar.return_value = [
        bad, bad.copy(), event("all-day", start=START, end={"date": "2030-01-08"}),
        event("backwards", hours=-1), event(None), event(["invalid-id"]),
        event("cancelled", status="cancelled"),
        {"id": "private", "summary": "Личные планы", "start": {}},
        {"summary": None}, None, "not-an-event",
    ]
    text = "\n".join(await reports.render_digest("day", START, START + dt.timedelta(days=1), START))
    assert "Встреч: 0 · Бот: 0 · Alter: 0" in text
    assert "неполными данными: 5" in text
    assert "Обзор может быть неполным" in text
    assert "Нет клиентских встреч" not in text
    assert "Личные планы" not in text


@pytest.mark.asyncio
async def test_healthy_empty_calendar_is_explicit(calendar):
    text = "\n".join(await reports.render_digest("day", START, START + dt.timedelta(days=1), START))
    assert "Нет клиентских встреч" in text
    assert "неполными данными" not in text


@pytest.mark.asyncio
async def test_no_descriptions_contacts_links_or_control_characters(calendar):
    calendar.return_value = [
        event("bot", "Анна\n\u202e @private_login https://example.invalid/private abc@example.invalid +7 000 999-00-00 "
              "tg://private/user example.invalid/session",
              description="description-secret", location="location-secret",
              attendees=[{"email": "attendee@example.invalid"}], htmlLink="https://example.invalid/calendar"),
        event("alter", "Борис (contact_login) (онлайн)", source="alter"),
        event("damaged", summary="Клиент записан external-secret-name"),
    ]
    text = "\n".join(await reports.render_digest("day", START, START + dt.timedelta(days=1), START))
    assert "Анна" in text and "Борис [Alter]" in text and "Без имени" in text
    for secret in ("private_login", "https:", "example.invalid", "999", "description-secret",
                   "location-secret", "contact_login", "external-secret-name", "\u202e", "tg://"):
        assert secret not in text


@pytest.mark.asyncio
async def test_results_separate_elapsed_ongoing_upcoming_and_union_overlaps(calendar):
    now = START + dt.timedelta(hours=12)
    calendar.return_value = [
        event("ended", start=now - dt.timedelta(hours=1)),
        event("ongoing", start=now - dt.timedelta(minutes=30)),
        event("at-now", source="alter", start=now),
        event("future", start=now + dt.timedelta(hours=2)),
    ]
    text = "\n".join(await reports.render_digest("week_result", START, START + dt.timedelta(days=7), now))
    assert "Встреч: 4 · Бот: 3 · Alter: 1" in text
    assert "Предположительно проведено: 1 · Отмечено пропусков: 0" in text
    assert "Идут сейчас: 2 · Ещё впереди: 1" in text
    assert "без двойного счёта пересечений): 3 ч 00 мин" in text
    assert "Итоги предварительные" in text
    assert "не подтверждает посещение" in text
    assert "Тестовый клиент" not in text  # Results need counts, not names.
    assert "Пн 07.01 · Встреч: 4" in text
    assert "Вс 13.01 · Встреч: 0" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["week_result", "month_result"])
async def test_results_read_current_marks_and_keep_presumed_held_separate_from_calendar_workload(calendar, mocker, kind):
    from appointment_bot import attendance
    now = START + dt.timedelta(hours=12)
    calendar.return_value = [
        event("held", start=START + dt.timedelta(hours=1)),
        event("no-show", start=START + dt.timedelta(hours=3)),
        event("alter-no-show", source="alter", start=START + dt.timedelta(hours=5)),
        event("cancelled", status="cancelled", start=START + dt.timedelta(hours=7)),
        event("outside", start=START - dt.timedelta(days=1)),
        event("ongoing", start=now), event("future", start=now + dt.timedelta(hours=2)),
    ]
    calendar.return_value.append(calendar.return_value[1].copy())
    mark_ids = frozenset({"no-show", "alter-no-show", "cancelled", "outside", "ongoing", "future", "deleted"})
    lookup = mocker.patch.object(attendance, "marked_occurrences", return_value=mark_ids)
    db = object()
    text = "\n".join(await reports.render_digest(kind, START, START + dt.timedelta(days=7), now, db=db))
    lookup.assert_called_once_with(db, calendar.return_value, now=now)
    assert "extendedProperties" in calendar.await_args.args[0]["fields"]
    assert "Встреч: 5 · Бот: 4 · Alter: 1" in text
    assert "Предположительно проведено: 1 · Отмечено пропусков: 2" in text
    assert "Идут сейчас: 1 · Ещё впереди: 1" in text
    assert "без двойного счёта пересечений): 5 ч 00 мин" in text
    assert "admin_attendance" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["day", "week_plan"])
async def test_schedule_plans_do_not_load_attendance_marks(calendar, mocker, kind):
    from appointment_bot import attendance
    lookup = mocker.patch.object(attendance, "marked_occurrences", side_effect=AssertionError("not needed"))
    await reports.render_digest(kind, START, START + dt.timedelta(days=7), START, db=object())
    lookup.assert_not_called()
    assert "extendedProperties" not in calendar.await_args.args[0]["fields"]


@pytest.mark.asyncio
async def test_results_never_turn_failed_attendance_read_into_zero_absences(calendar, mocker):
    from appointment_bot import attendance
    from appointment_bot.repositories import DatabaseOperationError
    calendar.return_value = [event()]
    mocker.patch.object(attendance, "marked_occurrences", side_effect=DatabaseOperationError("Unavailable"))
    with pytest.raises(DatabaseOperationError):
        await reports.render_digest("week_result", START, START + dt.timedelta(days=7), START, db=object())


@pytest.mark.asyncio
async def test_result_digest_uses_persisted_bot_identity_and_alter_marks(calendar, mocker, tmp_path):
    from appointment_bot import attendance
    from appointment_bot.config import settings
    from appointment_bot.database import Database
    db = Database(f"sqlite:///{(tmp_path / 'digest-attendance.sqlite3').as_posix()}")
    db.migrate()
    now = START + dt.timedelta(days=7)
    calendar.return_value = [
        event("bot", extendedProperties={"private": {"telegram_chat_id": "2001"}}),
        event("alter", source="alter", start=START + dt.timedelta(hours=2)),
        event("held", start=START + dt.timedelta(hours=4)),
    ]
    reader = mocker.patch.object(attendance.calendar, "get_event", new_callable=AsyncMock)
    service = attendance.AttendanceService(db, clock=lambda: now.timestamp())
    try:
        for source_event in calendar.return_value[:2]:
            reader.return_value = source_event
            snapshot = await service.get_event(settings.ADMIN_IDS[0], source_event["id"])
            await service.set_no_show(settings.ADMIN_IDS[0], source_event["id"], no_show=True,
                                      expected_calendar_key=snapshot.calendar_key,
                                      expected_version=snapshot.version, expected_start=snapshot.start,
                                      expected_end=snapshot.end, expected_identity=snapshot.identity)
        text = "\n".join(await reports.render_digest("week_result", START, now, now, db=db))
        assert "Встреч: 3 · Бот: 2 · Alter: 1" in text
        assert "Предположительно проведено: 1 · Отмечено пропусков: 2" in text
        assert "без двойного счёта пересечений): 3 ч 00 мин" in text
    finally:
        db.engine.dispose()


@pytest.mark.asyncio
async def test_duration_clips_at_period_end_without_counting_previous_day(calendar):
    end = START + dt.timedelta(days=1)
    calendar.return_value = [
        event("previous", start=START - dt.timedelta(hours=1), hours=5),
        event("late", start=end - dt.timedelta(minutes=30), hours=2),
    ]
    text = "\n".join(await reports.render_digest("week_result", START, end, end))
    assert "Встреч: 1 · Бот: 1 · Alter: 0" in text
    assert "без двойного счёта пересечений): 0 ч 30 мин" in text
    assert "Идут сейчас: 1" in text
    assert "Итоги предварительные" not in text


@pytest.mark.asyncio
async def test_month_results_group_partial_weeks_without_adjacent_months(calendar):
    first, end = midnight(dt.date(2030, 1, 1)), midnight(dt.date(2030, 2, 1))
    calendar.return_value = [
        event("before", start=first - dt.timedelta(hours=1)),
        event("first", start=first),
        event("middle", start=midnight(dt.date(2030, 1, 20)), source="alter"),
        event("last", start=end - dt.timedelta(hours=1)),
        event("next", start=end),
    ]
    text = "\n".join(await reports.render_digest("month_result", first, end, end))
    assert "01.01.2030 — 31.01.2030" in text
    assert "Встреч: 3 · Бот: 2 · Alter: 1" in text
    for row in ("01.01–06.01 · Встреч: 1", "07.01–13.01 · Встреч: 0",
                "14.01–20.01 · Встреч: 1", "21.01–27.01 · Встреч: 0", "28.01–31.01 · Встреч: 1"):
        assert row in text
    assert "Предположительно проведено: 3 · Отмечено пропусков: 0" in text


@pytest.mark.asyncio
async def test_many_long_unicode_names_are_bounded_and_omissions_exact(calendar):
    total = 1500
    calendar.return_value = [event(str(index), f"client-{index:04d}-" + "🙂" * 200,
                                   start=START + dt.timedelta(minutes=index % 1440))
                             for index in range(total)]
    messages = await reports.render_digest("day", START, START + dt.timedelta(days=1), START)
    assert len(messages) == reports.MAX_MESSAGES
    assert all(len(message.encode("utf-16-le")) // 2 <= reports.MAX_MESSAGE_UNITS for message in messages)
    text = "\n".join(messages)
    shown = text.count("client-")
    assert 0 < shown < total
    assert f"Не показано встреч: {total - shown}." in text
    assert f"Встреч: {total} · Бот: {total}" in text
    assert "не подтверждает посещение" in messages[-1]
    assert "Часть 12 из 12" in messages[-1]


@pytest.mark.asyncio
async def test_medium_calendar_chunks_keep_every_appointment(calendar):
    calendar.return_value = [event(str(index), f"Клиент {index:03d}-" + "я" * 75,
                                   start=START + dt.timedelta(minutes=index)) for index in range(90)]
    messages = await reports.render_digest("day", START, START + dt.timedelta(days=1), START)
    text = "\n".join(messages)
    assert 1 < len(messages) < reports.MAX_MESSAGES
    assert text.count("Клиент ") == 90
    assert "Не показано" not in text
    assert all(len(message.encode("utf-16-le")) // 2 <= reports.MAX_MESSAGE_UNITS for message in messages)


@pytest.mark.asyncio
async def test_calendar_errors_propagate_without_an_empty_report(calendar):
    calendar.side_effect = CalendarServiceError("Synthetic calendar failure")
    with pytest.raises(CalendarServiceError):
        await reports.render_digest("day", START, START + dt.timedelta(days=1), START)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,start,end,now", [
    ("unknown", START, START + dt.timedelta(days=1), START),
    ("day", START.replace(tzinfo=None), START + dt.timedelta(days=1), START),
    ("day", START, START + dt.timedelta(days=1), START.replace(tzinfo=None)),
    ("day", START, START, START),
    ("day", START, START - dt.timedelta(days=1), START),
    ("day", "not-datetime", START, START),
])
async def test_invalid_parameters_fail_before_calendar_read(calendar, kind, start, end, now):
    with pytest.raises(ValueError):
        await reports.render_digest(kind, start, end, now)
    calendar.assert_not_awaited()
