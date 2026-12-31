"""Administrator-on-behalf booking; SchedulerService owns all operation locks."""

import asyncio
import datetime as dt
from copy import deepcopy
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from . import google_calendar_services as calendar
from .calendar_event_types import event_interval
from .config import DEFAULT_TIMEZONE, MAX_ACTIVE_BOOKINGS, MAX_MANUAL_BOOKING_DAYS_AHEAD, settings
from .database_models import BlockedUser, Client, MeetingHistoryProfile, PendingRecurringOperation, PendingReschedule, RecurringBooking, RecurringPause
from .recurrence import FREQUENCIES, iter_occurrences, rule_snapshot, schedule_from_selection
from .recurring_reservations import other_recurring_times
from .recurring_pauses import pause_matches
from .waitlist import WaitlistService
from .therapist_absences import TherapistAbsenceService


class AdminBookingRejected(ValueError):
    """A safe user-facing refusal before any Calendar write."""


@dataclass(frozen=True)
class RegularSelection:
    frequency: str
    generation: str
    previous_rule: tuple

    def schedule(self, first, second=None):
        def moment(slot):
            times = event_interval(slot.get("start_obj"), slot.get("end_obj")) if isinstance(slot, dict) else None
            if not times or times[0].strftime("%H:%M") != slot.get("time_str"):
                raise AdminBookingRejected("Выберите дату и время заново.")
            return times[0].date().isoformat(), slot["time_str"]
        day, clock = moment(first)
        second_day, second_clock = moment(second) if second is not None else (None, None)
        try:
            return schedule_from_selection(self.frequency, day, clock, second_date=second_day, second_time=second_clock)
        except (TypeError, ValueError) as error:
            raise AdminBookingRejected("Проверьте периодичность и дни встреч.") from error


def _now():
    return dt.datetime.now(DEFAULT_TIMEZONE)


def _authorize(admin_id, client_id):
    if type(admin_id) is not int or admin_id not in settings.ADMIN_IDS:
        raise AdminBookingRejected("Эта операция доступна только администратору.")
    if type(client_id) is not int or not 0 < client_id < 2**63:
        raise AdminBookingRejected("Выберите действующего клиента из базы.")


def _snapshot(session, admin_id, client_id, expected=None, *, generation=None):
    _authorize(admin_id, client_id)
    # One fresh guard snapshot; never materialize client/block/pause ORM rows or
    # read private recovery payloads. Callers still recheck after Calendar awaits.
    query = select(
        Client.chat_id, Client.name, Client.telegram_contact, Client.reminder_hours,
        select(BlockedUser.chat_id).where(BlockedUser.chat_id == client_id).exists().label("blocked"),
        (select(PendingReschedule.chat_id).where(PendingReschedule.chat_id == client_id).exists()
         | select(PendingRecurringOperation.chat_id).where(
             PendingRecurringOperation.chat_id == client_id).exists()).label("pending"),
        RecurringPause.chat_id.label("pause_chat_id"), RecurringPause.phase.label("pause_phase"),
    ).select_from(Client).outerjoin(
        RecurringPause, RecurringPause.chat_id == Client.chat_id,
    ).where(Client.chat_id == client_id)
    if generation is not None:
        query = query.where(select(MeetingHistoryProfile.chat_id).where(
            MeetingHistoryProfile.chat_id == client_id, MeetingHistoryProfile.generation == generation).exists())
    client = session.execute(query).one_or_none()
    if client is None or client.blocked:
        raise AdminBookingRejected("Клиент удалён или заблокирован. Обновите список клиентов.")
    if client.pending:
        raise AdminBookingRejected("Дождитесь завершения переноса или изменения регулярного расписания этого клиента.")
    if client.pause_chat_id is not None and client.pause_phase != "active":
        raise AdminBookingRejected("Сначала дождитесь проверки отмен на время перерыва клиента.")
    result = {name: getattr(client, name) for name in ("chat_id", "name", "telegram_contact", "reminder_hours")}
    if expected is not None and result != expected:
        raise AdminBookingRejected("Данные клиента изменились. Откройте его карточку заново.")
    return result


def regular_rule(db, admin_id, client_id, expected, generation):
    if not generation:
        raise AdminBookingRejected("Профиль клиента изменился. Откройте карточку заново.")
    with db.get_session() as session:
        _snapshot(session, admin_id, client_id, expected, generation=generation)
        current = session.query(RecurringBooking).filter_by(chat_id=client_id).one_or_none()
        try:
            return rule_snapshot(current)
        except ValueError as error:
            raise AdminBookingRejected("Сначала проверьте действующее регулярное расписание клиента.") from error


def _local_state(db, admin_id, client_id, expected=None, *, generation=None, first_day=None, last_day=None):
    try:
        with db.get_session() as session:
            snapshot = _snapshot(session, admin_id, client_id, expected, generation=generation)
            constraints = WaitlistService._constraints(session, first_day=first_day, last_day=last_day)
            if constraints is None:
                raise AdminBookingRejected("Не удалось безопасно проверить регулярные резервы и переносы.")
            skips = {(rule.id, day) for rule, _ in constraints[0] for day in rule.skipped_dates}
            return snapshot, constraints, skips
    except SQLAlchemyError:
        raise AdminBookingRejected("Не удалось проверить данные клиента. Попробуйте позже.") from None


def _private(event):
    extended = event.get("extendedProperties") or {}
    return extended.get("private", {}) if isinstance(extended, dict) else {}


def _free(event):
    return bool(isinstance(event, dict) and event.get("status") != "cancelled"
                and isinstance(event.get("id"), str) and event["id"]
                and isinstance(event.get("etag"), str) and event["etag"]
                and isinstance(event.get("summary"), str)
                and event["summary"].strip() == settings.FREE_SLOT_SUMMARY.strip()
                and isinstance(_private(event), dict) and not _private(event).get("telegram_chat_id"))


def _slot(event):
    times = event_interval(event.get("start"), event.get("end"))
    return {"event_id": event["id"], "etag": event["etag"], "time_str": times[0].strftime("%H:%M"),
            "start_obj": deepcopy(event["start"]), "end_obj": deepcopy(event["end"]),
            **({"color_id": event["colorId"]} if event.get("colorId") else {})}


def _overlap(first, second):
    return first[0] < second[1] and second[0] < first[1]


def _reserved_intervals(client_id, constraints, skips, events, first_date, last_date):
    rules, transfers = constraints
    reserved = list(transfers)
    other_rules = [(rule, pause) for rule, pause in rules if rule.chat_id != client_id]
    if not other_rules:
        return reserved
    # One index for this fresh snapshot, not a scan of every event for each
    # occurrence. Retain the longest interval when starts coincide (also in UTC).
    ends_by_start = {}
    for event in events:
        if event.get("status") == "cancelled":
            continue
        times = event_interval(event.get("start"), event.get("end"))
        if times is not None:
            first, last = times
            ends_by_start[first] = max(ends_by_start.get(first, last), last)
    for rule, pause in other_rules:
        for day, time in iter_occurrences(rule, first_date, last_date):
            if (rule.id, day.isoformat()) in skips or pause_matches(pause, rule, day):
                continue
            start = DEFAULT_TIMEZONE.localize(dt.datetime.combine(day, dt.time.fromisoformat(time)))
            # Rules have no persisted duration. Prefer the actual published
            # interval; absent one, fail closed for the remainder of that day.
            end = ends_by_start.get(start)
            if end is None:
                end = DEFAULT_TIMEZONE.localize(dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min))
            reserved.append((start, end))
    return reserved


def _reservations(client_id, constraints, skips, events, first_date, last_date):
    try:
        return _reserved_intervals(client_id, constraints, skips, events, first_date, last_date)
    except (ValueError, TypeError, KeyError):
        raise AdminBookingRejected("Не удалось безопасно проверить регулярные резервы.") from None


def _available_interval(times, reservations, now):
    return (times is not None and times[0] > now
            and 0 <= (times[0].date() - now.date()).days < MAX_MANUAL_BOOKING_DAYS_AHEAD
            and not any(_overlap(times, reserved) for reserved in reservations))


def _allowed(slot, appointments, reservations, now):
    """Published free events remain available despite other calendar overlaps.

    The therapist explicitly opens these slots. Other events are neither busy
    vetoes nor permission to modify them. Keep durable bot reservations and
    reject malformed owned appointments independently of the overlap policy.
    The callers separately verify the target's free status and current ETag.
    """
    times = event_interval(slot.get("start_obj"), slot.get("end_obj"))
    return _available_interval(times, reservations, now) and all(
        event_interval(appointment.get("start"), appointment.get("end")) is not None for appointment in appointments)


class AdminBookingService:
    authorize = staticmethod(_authorize)

    def __init__(self, db, booking_service):
        self.db, self.booking_service = db, booking_service
        self.absences = TherapistAbsenceService(db)

    async def options(self, admin_id, client_id, *, expected_client=None, selected_date=None,
                      recurring=None, second_after=None):
        _authorize(admin_id, client_id)
        if recurring is not None and (not isinstance(recurring, RegularSelection)
                or recurring.frequency not in FREQUENCIES or not recurring.generation):
            raise AdminBookingRejected("Выберите регулярное расписание заново.")
        generation = recurring.generation if recurring else None
        with self.db.get_session() as session:
            snapshot = _snapshot(session, admin_id, client_id, expected_client, generation=generation)
        today = _now().date()
        last = today + dt.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)
        first = today
        if second_after is not None:
            if not recurring or recurring.frequency != "twice" or type(second_after) is not dt.date:
                raise AdminBookingRejected("Выберите первую встречу заново.")
            first = max(today, second_after + dt.timedelta(days=1))
            last = min(last, second_after + dt.timedelta(days=6))
        if selected_date is not None:
            if type(selected_date) is not dt.date or not first <= selected_date <= last:
                raise AdminBookingRejected("Выберите дату в ближайшие 31 день.")
            first = last = selected_date
        if first > last:
            return {"client": snapshot, "appointments": [], "slots_by_date": {}, "limit_reached": False}
        first_context = first - dt.timedelta(days=1)
        appointments, events = await asyncio.gather(
            calendar.get_raw_user_appointments(client_id),
            calendar.get_booking_calendar_events(first_context, last + dt.timedelta(days=1)),
        )
        appointment_times = [event_interval(event.get("start"), event.get("end")) for event in appointments]
        if None in appointment_times:
            raise AdminBookingRejected("У существующей записи клиента не определено время. Проверьте календарь.")
        snapshot, constraints, skips = _local_state(self.db, admin_id, client_id, snapshot,
            generation=generation, first_day=first_context, last_day=last)
        retained, occupied = appointment_times, set()
        if recurring:
            rules = [rule for rule, _ in constraints[0]]
            current_rule = rule_snapshot(next((rule for rule in rules if rule.chat_id == client_id), None))
            if current_rule != recurring.previous_rule:
                raise AdminBookingRejected("Регулярное расписание изменилось. Откройте карточку заново.")
            with self.db.get_session() as session:
                occupied = other_recurring_times(session, client_id, rules=rules)
            if current_rule:
                retained = [times for event, times in zip(appointments, appointment_times)
                            if not (_private(event).get("booking_origin") == "recurring" and
                                    _private(event).get("recurring_subscription_id") == str(current_rule[0]))]
        if len(retained) >= MAX_ACTIVE_BOOKINGS:
            return {"client": snapshot, "appointments": appointments, "slots_by_date": {}, "limit_reached": True}
        reservations = _reservations(client_id, constraints, skips, events, first_context, last)
        fresh_events = {event.get("id"): event for event in events}
        filtered = {}
        now = _now()
        slots = calendar.free_slots_from_events(
            events, first, last, minimum_lead_time_hours=0, include_recommendations=True, now=now,
        )
        for day, day_slots in slots.items():
            for slot in day_slots:
                event = fresh_events.get(slot.get("event_id"))
                times = event_interval(slot.get("start_obj"), slot.get("end_obj"))
                if (not _free(event) or event["etag"] != slot.get("etag") or not _available_interval(times, reservations, now)
                        or event_interval(event.get("start"), event.get("end")) != times):
                    continue
                if recurring:
                    date = times[0].date()
                    phases = ((date.toordinal() // 7 % 2),) if recurring.frequency == "fortnightly" else (0, 1)
                    if (any((date.weekday(), slot["time_str"], phase) in occupied for phase in phases)
                            or any(_overlap(times, other) for other in retained)):
                        continue
                filtered.setdefault(day, []).append(slot)
        return {"client": snapshot, "appointments": appointments,
                "slots_by_date": self.absences.filter_slots(filtered), "limit_reached": False}

    async def book_recurring(self, replacements, admin_id, client_id, expected_client, recurring, first, second=None):
        """Validate the selected dates; the shared replacement owns the claim and the client notification."""
        _authorize(admin_id, client_id)
        if not isinstance(recurring, RegularSelection) or not isinstance(expected_client, dict):
            raise AdminBookingRejected("Откройте карточку и выберите расписание заново.")
        rule = recurring.schedule(first, second)
        if regular_rule(self.db, admin_id, client_id, expected_client, recurring.generation) != recurring.previous_rule:
            raise AdminBookingRejected("Регулярное расписание изменилось. Откройте карточку заново.")
        selected = [first, second] if second else [first]
        intervals = [event_interval(slot["start_obj"], slot["end_obj"]) for slot in selected]
        now = _now()
        if any(not _available_interval(times, (), now) for times in intervals):
            raise AdminBookingRejected("Выберите будущую дату в ближайшие 31 день.")
        first_day, last_day = intervals[0][0].date() - dt.timedelta(days=1), intervals[-1][1].date()
        events = await calendar.get_booking_calendar_events(first_day, last_day)
        client, constraints, skips = _local_state(self.db, admin_id, client_id, expected_client,
            generation=recurring.generation, first_day=first_day, last_day=last_day)
        reservations = _reservations(client_id, constraints, skips, events, first_day, last_day)
        by_id = {event.get("id"): event for event in events}
        for slot, times in zip(selected, intervals):
            event = by_id.get(slot.get("event_id"))
            if (not _free(event) or event["etag"] != slot.get("etag") or event_interval(event.get("start"), event.get("end")) != times
                    or not _available_interval(times, reservations, _now())):
                raise AdminBookingRejected("Выбранное время уже недоступно. Выберите расписание заново.")
        return await replacements.start(client_id, user_name=client["name"], telegram_contact=client["telegram_contact"],
            slot_info=first, second_slot_info=second, expected_rule=recurring.previous_rule, booked_by_admin=admin_id,
            profile_generation=recurring.generation, **rule)

    async def book(self, admin_id, client_id, expected_client, slot):
        _authorize(admin_id, client_id)
        if not isinstance(expected_client, dict) or not isinstance(slot, dict):
            raise AdminBookingRejected("Подтверждение устарело. Выберите клиента и время заново.")
        snapshot, _, _ = _local_state(self.db, admin_id, client_id, expected_client)
        selected = event_interval(slot.get("start_obj"), slot.get("end_obj"))
        if (selected is None or not isinstance(slot.get("event_id"), str)
                or not isinstance(slot.get("etag"), str) or not slot["etag"]
                or selected[0] <= _now()
                or not 0 <= (selected[0].date() - _now().date()).days < MAX_MANUAL_BOOKING_DAYS_AHEAD):
            raise AdminBookingRejected("Это время уже недоступно. Выберите будущую дату и время.")
        first = selected[0].date() - dt.timedelta(days=1)
        last = selected[1].date()
        target, appointments, events = await asyncio.gather(
            calendar.get_event(slot["event_id"]), calendar.get_raw_user_appointments(client_id),
            calendar.get_booking_calendar_events(first, last),
        )
        if (not _free(target) or target["etag"] != slot["etag"]
                or event_interval(target.get("start"), target.get("end")) != selected):
            raise calendar.CalendarConflictError("Время занято или изменилось. Обновите список свободных слотов.")
        snapshot, constraints, skips = _local_state(self.db, admin_id, client_id, snapshot)
        reservations = _reservations(client_id, constraints, skips, events, first, last)
        fresh_slot = _slot(target)

        def validate():
            _local_state(self.db, admin_id, client_id, snapshot)
            self.absences.ensure_available(fresh_slot["start_obj"], fresh_slot["end_obj"])
            if not _allowed(fresh_slot, appointments, reservations, _now()):
                raise AdminBookingRejected("Время уже недоступно, зарезервировано или записи клиента требуют проверки.")

        validate()
        result = await self.booking_service._book_appointment_unlocked(
            client_id, snapshot["name"], snapshot["telegram_contact"], fresh_slot,
            booked_by_admin=admin_id, active_appointments=appointments, validate_before_write=validate,
        )
        return {"booked": bool(result), "client": snapshot, "slot": fresh_slot,
                "admin_notification_key": result.notification_key,
                "client_notification_key": result.client_notification_key}
