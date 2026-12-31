"""On-behalf actions under SchedulerService locks, never handler impersonation."""

import asyncio

from . import google_calendar_services as calendar
from .admin_booking import AdminBookingRejected, _authorize, _local_state, _allowed, _reservations, _now
from .rescheduling import future_owned, interval, suitable_slot
from .scheduler_recurring import record_recurring_skip
from .services import AppointmentNotFoundError, AppointmentOwnershipError


def _source(source, client_id):
    properties = source.get("extendedProperties") if isinstance(source, dict) else None
    if (not isinstance(source, dict) or not isinstance(properties, dict)
            or not isinstance(properties.get("private"), dict)
            or not all(isinstance(source.get(key), str) and source[key] for key in ("id", "etag"))
            or not future_owned(source, client_id)):
        raise AdminBookingRejected("Выберите действующую будущую встречу этого клиента.")


def _expected(profile, client_id):
    if (not isinstance(profile, dict) or set(profile) != {"chat_id", "name", "telegram_contact", "reminder_hours"}
            or profile.get("chat_id") != client_id):
        raise AdminBookingRejected("Подтверждение устарело. Откройте карточку клиента заново.")


async def cancel(scheduler, admin_id, client_id, expected_client, source):
    _authorize(admin_id, client_id)
    _expected(expected_client, client_id)
    _source(source, client_id)
    snapshot, _, _ = _local_state(scheduler.db, admin_id, client_id, expected_client)

    def validate():
        _local_state(scheduler.db, admin_id, client_id, snapshot)
        _source(source, client_id)

    try:
        result = await scheduler.booking_service._cancel_appointment_unlocked(
            source["id"], client_id, expected_etag=source["etag"],
            validate_before_write=validate, cancelled_by_admin=admin_id,
        )
    except (AppointmentNotFoundError, AppointmentOwnershipError):
        raise AdminBookingRejected("Встреча уже удалена или изменилась. Обновите карточку клиента.") from None
    record_recurring_skip(scheduler.db, client_id, result)
    return {"cancelled": bool(result), "client_notification_key": result.client_notification_key}


async def reschedule(scheduler, admin_id, client_id, expected_client, source, slot):
    _authorize(admin_id, client_id)
    _expected(expected_client, client_id)
    _source(source, client_id)
    if not isinstance(slot, dict) or not suitable_slot(source, slot):
        raise AdminBookingRejected("Выберите свободный слот той же длительности, не менее чем за 14 часов.")
    snapshot, _, _ = _local_state(scheduler.db, admin_id, client_id, expected_client)
    start, end = interval({"start": slot["start_obj"], "end": slot["end_obj"]})
    first, last = start.date(), end.date()
    appointments, events = await asyncio.gather(
        calendar.get_raw_user_appointments(client_id), calendar.get_booking_calendar_events(first, last),
    )
    appointments = [event for event in appointments if event.get("id") != source["id"]]
    events = [event for event in events if event.get("id") != source["id"]]

    def validate():
        _, constraints, skips = _local_state(scheduler.db, admin_id, client_id, snapshot)
        _source(source, client_id)
        reservations = _reservations(client_id, constraints, skips, events, first, last)
        if not _allowed(slot, appointments, reservations, _now()):
            raise AdminBookingRejected("Новое время недоступно, зарезервировано или записи клиента требуют проверки.")

    validate()
    result = await scheduler.rescheduling.start(
        client_id, source, slot, validate_before_write=validate,
        booked_by_admin=admin_id, expected_client=snapshot,
    )
    return {"status": result.status, "message": result.message,
            "client_notification_key": f"{result.notification_key}:client"
            if scheduler.notifications is not None and result.notification_key and result.status != "pending" else None}
