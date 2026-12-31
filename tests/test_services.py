# Файл: tests/test_services.py
import asyncio

import pytest
from unittest.mock import AsyncMock

# --- ИЗМЕНЕНО: импорты теперь начинаются с имени пакета ---
from appointment_bot import google_calendar_services as gc_services
from appointment_bot.services import (
    AppointmentNotFoundError,
    AppointmentOwnershipError,
    BookingLimitReachedError,
    BulkCancellationResult,
    BookingService,
    CancellationResult,
)
from appointment_bot.config import MAX_ACTIVE_BOOKINGS
from appointment_bot.containers import Container
from appointment_bot.database import Database


def test_booking_service_is_shared_by_handlers_and_scheduler():
    container = Container()
    container.db.override(Database("sqlite:///:memory:"))
    booking_service = container.booking_service()
    scheduler_service = container.scheduler_service()

    assert booking_service is container.booking_service()
    assert scheduler_service.booking_service is booking_service


@pytest.mark.asyncio
@pytest.mark.parametrize("count, reached", [
    pytest.param(0, False, id="first-booking"),
    pytest.param(1, True, id="no-proof-of-prior-session"),
    pytest.param(MAX_ACTIVE_BOOKINGS, True, id="at-limit"),
])
async def test_check_booking_limit_reads_current_clients_appointments(mocker, count, reached):
    mock_get_appointments = mocker.patch(
        'appointment_bot.google_calendar_services.get_raw_user_appointments',
        new_callable=AsyncMock,
        return_value=[{'id': f'event{i}'} for i in range(count)],
    )
    result = await BookingService().check_booking_limit(123)

    mock_get_appointments.assert_awaited_once_with(123)
    assert result is reached


@pytest.mark.asyncio
async def test_book_appointment_success(mocker):
    """
    Тест: успешное создание записи.
    Ожидаем: True и вызов правильных методов у gc_services.
    """
    mock_update = mocker.patch(
        'appointment_bot.google_calendar_services.update_event',
        new_callable=AsyncMock,
        return_value={'id': 'free_slot_1'}
    )
    mocker.patch(
        'appointment_bot.google_calendar_services.get_raw_user_appointments',
        new_callable=AsyncMock,
        return_value=[],
    )

    # 2. Выполнение:
    service = BookingService()
    slot_info = {
        'event_id': 'free_slot_1',
        'etag': '"version-1"',
        'start_obj': {'dateTime': '2030-01-01T10:00:00+03:00'},
        'end_obj': {'dateTime': '2030-01-01T11:00:00+03:00'}
    }
    result = await service.book_appointment(123, 'Тестовый Юзер', '@test_user', slot_info)

    # 3. Проверка:
    assert result is True
    mock_update.assert_awaited_once()
    event_id, event_body, etag = mock_update.await_args.args
    assert event_id == 'free_slot_1'
    assert etag == '"version-1"'
    private_properties = event_body['extendedProperties']['private']
    assert private_properties == {
        'telegram_chat_id': '123',
        'booking_origin': 'manual',
        'bot_free_color_id': 'default',
    }


@pytest.mark.asyncio
async def test_recurring_booking_contains_rule_identity(mocker):
    update = mocker.patch(
        'appointment_bot.google_calendar_services.update_event',
        new_callable=AsyncMock,
        return_value={'id': 'recurring-slot'},
    )
    mocker.patch(
        'appointment_bot.google_calendar_services.get_raw_user_appointments',
        new_callable=AsyncMock,
        return_value=[],
    )
    slot_info = {
        'event_id': 'recurring-slot',
        'etag': '"version-2"',
        'start_obj': {'dateTime': '2030-01-01T10:00:00+03:00'},
        'end_obj': {'dateTime': '2030-01-01T11:00:00+03:00'},
    }

    await BookingService().book_appointment(
        chat_id=123,
        user_name='Тестовый Юзер',
        telegram_contact=None,
        slot_info=slot_info,
        recurring_subscription_id=42,
    )

    private_properties = update.await_args.args[1]['extendedProperties']['private']
    assert private_properties == {
        'telegram_chat_id': '123',
        'booking_origin': 'recurring',
        'recurring_subscription_id': '42',
        'bot_free_color_id': 'default',
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("subscription_id,limit", [(None, 1), (12, MAX_ACTIVE_BOOKINGS)])
async def test_concurrent_bookings_cannot_exceed_user_limit(mocker, subscription_id, limit):
    current_appointments = [{"id": f"existing-{i}"} for i in range(limit - 1)]

    async def get_current_appointments(_chat_id):
        return list(current_appointments)

    get_appointments = mocker.patch(
        'appointment_bot.google_calendar_services.get_raw_user_appointments',
        new_callable=AsyncMock,
        side_effect=get_current_appointments,
    )

    update_started = asyncio.Event()
    allow_update = asyncio.Event()

    async def update_event(event_id, _event_body, _etag, *, before_write=None):
        update_started.set()
        await allow_update.wait()
        if before_write is not None:
            before_write()
        current_appointments.append({'id': event_id})
        return {'id': event_id}

    update = mocker.patch(
        'appointment_bot.google_calendar_services.update_event',
        new_callable=AsyncMock,
        side_effect=update_event,
    )
    service = BookingService()

    def slot(event_id):
        return {
            'event_id': event_id,
            'etag': f'"{event_id}"',
            'start_obj': {'dateTime': '2030-01-01T10:00:00+03:00'},
            'end_obj': {'dateTime': '2030-01-01T11:00:00+03:00'},
        }

    first_booking = asyncio.create_task(
        service.book_appointment(123, 'Клиент', None, slot('slot-a'), recurring_subscription_id=subscription_id)
    )
    await asyncio.wait_for(update_started.wait(), timeout=5)
    second_booking = asyncio.create_task(
        service.book_appointment(123, 'Клиент', None, slot('slot-b'), recurring_subscription_id=subscription_id)
    )
    await asyncio.sleep(0)

    # Пока первая запись держит блокировку, вторая не может даже проверить
    # устаревший лимит.
    assert get_appointments.await_count == 1
    allow_update.set()
    results = await asyncio.gather(
        first_booking,
        second_booking,
        return_exceptions=True,
    )

    assert sum(result is True for result in results) == 1
    assert sum(isinstance(result, BookingLimitReachedError) for result in results) == 1
    assert update.await_count == 1
    assert len(current_appointments) == limit


@pytest.mark.asyncio
async def test_check_booking_limit_uses_preloaded_appointments(mocker):
    get_appointments = mocker.patch(
        'appointment_bot.google_calendar_services.get_raw_user_appointments',
        new_callable=AsyncMock,
    )

    result = await BookingService().check_booking_limit(
        123,
        active_appointments=[],
    )

    assert result is False
    get_appointments.assert_not_awaited()


@pytest.mark.asyncio
async def test_book_appointment_rejects_slot_without_etag():
    service = BookingService()
    slot_info = {
        'event_id': 'free_slot_1',
        'start_obj': {'dateTime': '...'},
        'end_obj': {'dateTime': '...'}
    }

    with pytest.raises(gc_services.CalendarConflictError):
        await service.book_appointment(123, 'Тестовый Юзер', '@test_user', slot_info)


@pytest.mark.asyncio
async def test_cancel_appointment_checks_owner(mocker):
    mocker.patch(
        'appointment_bot.google_calendar_services.get_event',
        new_callable=AsyncMock,
        return_value={
            'id': 'event-1',
            'etag': '"version-1"',
            'start': {'dateTime': '2030-01-01T10:00:00+03:00'},
            'end': {'dateTime': '2030-01-01T11:00:00+03:00'},
            'extendedProperties': {'private': {'telegram_chat_id': '999'}},
        }
    )
    update_event = mocker.patch(
        'appointment_bot.google_calendar_services.update_event',
        new_callable=AsyncMock,
    )

    with pytest.raises(AppointmentOwnershipError):
        await BookingService().cancel_appointment('event-1', chat_id=123)

    update_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_appointment_updates_event_atomically(mocker):
    mocker.patch(
        'appointment_bot.google_calendar_services.get_event',
        new_callable=AsyncMock,
        return_value={
            'id': 'event-1',
            'etag': '"version-2"',
            'start': {'dateTime': '2030-01-01T10:00:00+03:00'},
            'end': {'dateTime': '2030-01-01T11:00:00+03:00'},
            'extendedProperties': {'private': {'telegram_chat_id': '123'}},
        }
    )
    update_event = mocker.patch(
        'appointment_bot.google_calendar_services.update_event',
        new_callable=AsyncMock,
        return_value={'id': 'event-1'}
    )

    result = await BookingService().cancel_appointment('event-1', chat_id=123)

    assert result is True
    update_event.assert_awaited_once()
    _, event_body, etag = update_event.await_args.args
    assert etag == '"version-2"'
    assert 'extendedProperties' not in event_body


@pytest.mark.asyncio
async def test_cancel_recurring_appointment_returns_rule_and_local_occurrence(mocker):
    mocker.patch(
        'appointment_bot.google_calendar_services.get_event',
        new_callable=AsyncMock,
        return_value={
            'id': 'event-recurring',
            'etag': '"version-3"',
            'summary': 'Клиент записан (Анна)',
            'start': {'dateTime': '2030-01-09T07:00:00+00:00'},
            'end': {'dateTime': '2030-01-09T08:00:00+00:00'},
            'extendedProperties': {'private': {
                'telegram_chat_id': '123',
                'booking_origin': 'recurring',
                'recurring_subscription_id': '42',
            }},
        },
    )
    mocker.patch(
        'appointment_bot.google_calendar_services.update_event',
        new_callable=AsyncMock,
        return_value={'id': 'event-recurring'},
    )

    result = await BookingService().cancel_appointment_with_details(
        'event-recurring',
        chat_id=123,
    )

    assert result == CancellationResult(
        cancelled=True,
        target_date='2030-01-09',
        target_time='10:00',
        recurring_subscription_id=42,
    )


@pytest.mark.asyncio
async def test_bulk_cancellation_continues_after_individual_failures():
    service = BookingService()
    service._cancel_appointment_unlocked = AsyncMock(side_effect=[
        True,
        AppointmentNotFoundError("already gone"),
        gc_services.CalendarConflictError("changed"),
        True,
    ])

    result = await service.cancel_appointments(
        ["event-1", "event-2", "event-3", "event-4"],
        chat_id=123,
    )

    assert result == BulkCancellationResult(
        requested=4,
        cancelled=2,
        already_absent=1,
        failed=1,
    )
    assert service._cancel_appointment_unlocked.await_count == 4


@pytest.mark.asyncio
async def test_booking_limit_does_not_hide_calendar_failure(mocker):
    mocker.patch(
        'appointment_bot.google_calendar_services.get_raw_user_appointments',
        new_callable=AsyncMock,
        side_effect=gc_services.CalendarUnavailableError('offline')
    )

    with pytest.raises(gc_services.CalendarUnavailableError):
        await BookingService().check_booking_limit(123)


@pytest.mark.asyncio
async def test_delete_all_processes_future_and_old_appointments(mocker):
    mocker.patch(
        'appointment_bot.google_calendar_services.get_all_user_appointments',
        new_callable=AsyncMock,
        return_value=[
            {
                'id': 'future-event',
                'etag': '"future"',
                'start': {'dateTime': '2099-01-01T10:00:00+03:00'},
            },
            {
                'id': 'past-event',
                'etag': '"past"',
                'start': {'dateTime': '2000-01-01T10:00:00+03:00'},
                'extendedProperties': {'private': {'telegram_chat_id': '123'}},
            },
        ]
    )
    delete_event = mocker.patch(
        'appointment_bot.google_calendar_services.delete_event',
        new_callable=AsyncMock,
        return_value=True,
    )
    service = BookingService()
    service._cancel_appointment_unlocked = AsyncMock(return_value=True)

    result = await service.cancel_all_user_appointments(123)

    assert result == 2
    service._cancel_appointment_unlocked.assert_awaited_once_with('future-event', 123)
    delete_event.assert_awaited_once_with('past-event', '"past"')


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [
    {}, {"extendedProperties": None}, {"extendedProperties": []},
    {"extendedProperties": {"private": None}},
    {"extendedProperties": {"private": []}},
    {"extendedProperties": {"private": {"telegram_chat_id": "456"}}},
    {"extendedProperties": {"private": {"telegram_chat_id": True}}},
    {"extendedProperties": {"private": {"telegram_chat_id": 123.0}}},
    {"extendedProperties": {"private": {"telegram_chat_id": "123"}}, "etag": None},
    {"extendedProperties": {"private": {"telegram_chat_id": "123"}}, "etag": ""},
    {"extendedProperties": {"private": {"telegram_chat_id": "123"}}, "etag": " "},
    {"extendedProperties": {"private": {"telegram_chat_id": "123"}}, "etag": 17},
])
async def test_delete_all_requires_explicit_snapshot_owner_and_etag(mocker, metadata):
    mocker.patch.object(gc_services, "get_all_user_appointments", new=AsyncMock(return_value=[{
        "id": "past-event", "etag": '"past"',
        "start": {"dateTime": "2000-01-01T10:00:00+03:00"}, **metadata,
    }]))
    deletion = mocker.patch.object(gc_services, "delete_event", new_callable=AsyncMock)
    with pytest.raises(gc_services.CalendarConflictError):
        await BookingService().cancel_all_user_appointments(123)
    deletion.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [123, "123"])
async def test_delete_all_preserves_owned_etag_without_extra_calendar_read(mocker, owner):
    mocker.patch.object(gc_services, "get_all_user_appointments", new=AsyncMock(return_value=[{
        "id": "past-event", "etag": '"owned-snapshot"',
        "start": {"dateTime": "2000-01-01T10:00:00+03:00"},
        "extendedProperties": {"private": {"telegram_chat_id": owner}},
    }]))
    deletion = mocker.patch.object(gc_services, "delete_event", new=AsyncMock(return_value=True))
    read = mocker.patch.object(gc_services, "get_event", new_callable=AsyncMock)
    assert await BookingService().cancel_all_user_appointments(123) == 1
    deletion.assert_awaited_once_with("past-event", '"owned-snapshot"')
    read.assert_not_awaited()
