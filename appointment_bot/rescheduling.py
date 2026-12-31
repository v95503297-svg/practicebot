"""Recoverable move: claim the new slot, then release the old one with CAS.

Google Calendar has no cross-event transaction. A SQLite intent precedes every
write; operation markers let recovery distinguish our writes from external edits.
Call through SchedulerService, which excludes other client-data jobs while moving.
"""

import datetime as dt
import json
import hashlib
import logging
import re
import secrets
from copy import deepcopy
from dataclasses import dataclass

from . import booking_policy
from . import google_calendar_services as calendar
from .calendar_event_types import appointment_source, event_interval
from .calendar_colors import BOOKING_COLOR_ID, FREE_COLOR_PROPERTY, remember_free_color, restored_color, current_color
from .config import BOOKING_LEAD_TIME_HOURS, DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD, settings
from .database_models import PendingReschedule, RecurringBooking, RecurringBookingSkip, RecurringPause, SentReminder, Client, BlockedUser
from .recurrence import matches_occurrence

logger = logging.getLogger(__name__)


class RescheduleRejected(ValueError):
    """No calendar mutation was made; refresh the selection."""


def private(event):
    return (event or {}).get("extendedProperties", {}).get("private", {})


def owned(event, chat_id):
    return bool(event and event.get("status") != "cancelled"
                and appointment_source(event.get("summary")) == "bot"
                and private(event).get("telegram_chat_id") == str(chat_id))


def interval(event):
    return event_interval((event or {}).get("start"), (event or {}).get("end"))


def future_owned(event, chat_id):
    times = interval(event)
    return bool(owned(event, chat_id) and times and event.get("etag")
                and times[0] > dt.datetime.now(DEFAULT_TIMEZONE))


def _require_future_events(*events):
    now = dt.datetime.now(DEFAULT_TIMEZONE)
    if any((times := interval(event)) is None or times[0] <= now for event in events):
        raise RescheduleRejected("Встреча уже началась. Нужна проверка переноса.")


def suitable_slot(source, slot):
    """A move preserves session length and cannot overlap its current interval."""
    old = interval(source)
    new = event_interval(slot.get("start_obj"), slot.get("end_obj"))
    now = dt.datetime.now(DEFAULT_TIMEZONE)
    return bool(old and new and slot.get("etag") and slot.get("event_id") != source.get("id")
                and new[1] - new[0] == old[1] - old[0]
                and (new[1] <= old[0] or new[0] >= old[1])
                and new[0] >= now + dt.timedelta(hours=BOOKING_LEAD_TIME_HOURS)
                and 0 <= (new[0].date() - now.date()).days < MAX_MANUAL_BOOKING_DAYS_AHEAD)


def _matches(event, body):
    """Calendar may normalize dates/timezone fields; compare actual instants."""
    return bool(event and event.get("status") != "cancelled"
                and event.get("summary") == body.get("summary")
                and ("description" not in body or event.get("description", "") == body["description"])
                and ("colorId" not in body or event.get("colorId") == body["colorId"])
                and interval(event) == interval(body)
                and interval(event) is not None
                and all(private(event).get(key) == value for key, value in private(body).items()))


def _free_body(event):
    return {"summary": settings.FREE_SLOT_SUMMARY,
            "start": deepcopy(event["start"]), "end": deepcopy(event["end"]),
            **(restored_color(event) if private(event).get("telegram_chat_id") else current_color(event))}


def _fingerprint(event):
    # Editing a sibling instance can change these server-generated version fields.
    # All other fields (including added attendees/location/properties) must match.
    content = {key: value for key, value in (event or {}).items() if key not in ("etag", "updated", "sequence")}
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _label(event):
    return interval(event)[0].strftime("%d.%m.%Y в %H:%M")


def _validate_pending(data, chat_id):
    """Check durable intent relationships before recovery reads or writes Calendar.

    Keep the original unversioned journal format: older valid intents need not
    contain newer optional colour or admin fields. A hash validates its shape,
    not authenticity; the source snapshot deliberately omits description.
    """
    def identity(value):
        return isinstance(value, str) and 0 < len(value) <= 1024

    def digest(value, length):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value)

    if (not isinstance(data, dict) or data.get("phase") not in ("claim", "release", "rollback", "review")
            or not digest(data.get("operation"), 32)
            or not digest(data.get("source_fingerprint"), 64)
            or type(data.get("skip_created")) is not bool):
        raise ValueError("Invalid reschedule envelope")
    source, target = data["source"], data["target"]
    booking, released, free_target = data["booking"], data["released"], data["free_target"]
    source_times, target_times = interval(source), interval(booking)
    if (not owned(source, chat_id) or not identity(source.get("id")) or not identity(source.get("etag"))
            or not identity(target.get("id")) or not identity(target.get("etag"))
            or target["id"] == source["id"] or source_times is None or target_times is None
            or not owned(booking, chat_id) or booking["summary"] != source["summary"]
            or private(booking).get("reschedule_id") != data["operation"]
            or private(booking).get("booking_origin") != "manual"
            or interval(free_target) != target_times or free_target.get("summary") != settings.FREE_SLOT_SUMMARY
            or private(free_target).get("telegram_chat_id")
            or interval(released) != source_times or released.get("summary") != settings.FREE_SLOT_SUMMARY
            or private(released) != {"reschedule_release": data["operation"]}
            or source_times[1] - source_times[0] != target_times[1] - target_times[0]
            or (source_times[0] < target_times[1] and target_times[0] < source_times[1])):
        raise ValueError("Invalid reschedule event relationship")
    claimed = data.get("claimed_fingerprint")
    if ((data["phase"] in ("release", "rollback") or claimed is not None) and not digest(claimed, 64)):
        raise ValueError("Invalid claimed event fingerprint")
    skip = data.get("skip")
    if ("skip" not in data or (data["skip_created"] and skip is None)
            or (skip is not None and (not isinstance(skip, list) or len(skip) != 2
                or type(skip[0]) is not int or skip[0] <= 0
                or skip[1] != source_times[0].date().isoformat()
                or private(source).get("recurring_subscription_id") not in (None, str(skip[0]))))
            or (data["phase"] == "claim" and (skip is not None or data["skip_created"]))):
        raise ValueError("Invalid reschedule skip")
    if "admin_actor" in data or "admin_client" in data:
        client = data.get("admin_client")
        if (type(data.get("admin_actor")) is not int or data["admin_actor"] <= 0
                or not isinstance(client, dict)
                or set(client) != {"chat_id", "name", "telegram_contact", "reminder_hours"}
                or type(client["chat_id"]) is not int or client["chat_id"] != chat_id
                or not isinstance(client["name"], str)
                or (client["telegram_contact"] is not None and not isinstance(client["telegram_contact"], str))
                or (client["reminder_hours"] is not None and type(client["reminder_hours"]) not in (int, float))):
            raise ValueError("Invalid on-behalf reschedule identity")


@dataclass(frozen=True)
class RescheduleResult:
    status: str  # success, unchanged, pending, review
    old: str
    new: str
    client_label: str = ""
    notification_key: str = ""

    @property
    def message(self):
        if self.status == "success":
            return (f"✅ Встреча перенесена\n\nБыло: {self.old}\nТеперь: {self.new}\n\n"
                    "Перенесена только эта встреча. Регулярное расписание, если оно есть, не изменилось.")
        if self.status == "unchanged":
            return "Перенос не выполнен. Бот не отменял старую запись. Проверьте актуальное время в «Моих записях»."
        if self.status == "review":
            return ("Календарь изменился во время переноса. Нужна проверка терапевтом; "
                    "повторный перенос пока недоступен. Свяжитесь с терапевтом для уточнения времени.")
        return ("Проверяю результат переноса: календарь временно не отвечает. "
                "Повторять действие не нужно — бот продолжит проверку автоматически и сообщит результат.")


class RescheduleService:
    def __init__(self, db, notifications=None):
        self.db = db
        self.notifications = notifications
        from .therapist_absences import TherapistAbsenceService
        self.absences = TherapistAbsenceService(db)

    def pending(self, chat_id):
        from .repositories import DatabaseOperationError
        with self.db.get_session() as session:
            row = session.get(PendingReschedule, chat_id)
            if row is None:
                return None
            try:
                data = json.loads(row.payload)
                _validate_pending(data, chat_id)
                if data["skip"] is not None:
                    rule = session.get(RecurringBooking, data["skip"][0])
                    if rule is None or rule.chat_id != chat_id:
                        raise ValueError("Reschedule rule owner changed")
                return data
            except (KeyError, ValueError, TypeError, AttributeError, IndexError):
                raise DatabaseOperationError("Журнал переноса повреждён; автоматические изменения остановлены, нужна проверка терапевтом.") from None

    @staticmethod
    def _row(session, chat_id, data):
        from .repositories import DatabaseOperationError
        row = session.get(PendingReschedule, chat_id)
        try:
            if row is None or json.loads(row.payload).get("operation") != data["operation"]:
                raise ValueError
        except (ValueError, TypeError, AttributeError, KeyError):
            raise DatabaseOperationError("Журнал переноса изменился. Откройте запись заново.") from None
        return row

    def pending_ids(self, *, after_id=None, limit=None):
        with self.db.get_session() as session:
            query = session.query(PendingReschedule.chat_id)
            if after_id is not None:
                query = query.filter(PendingReschedule.chat_id > after_id)
            query = query.order_by(PendingReschedule.chat_id)
            if limit is not None:
                if type(limit) is not int or not 1 <= limit <= 100:
                    raise ValueError('Invalid reschedule recovery batch.')
                query = query.limit(limit)
            return [row[0] for row in query.all()]

    @staticmethod
    def _ensure_pause_settled(session, chat_id):
        from .repositories import DatabaseOperationError, ensure_recurring_operation_settled
        try:
            ensure_recurring_operation_settled(session, chat_id)
        except DatabaseOperationError as error:
            raise RescheduleRejected(str(error)) from None
        pause = session.get(RecurringPause, chat_id)
        if pause is not None and pause.phase == "releasing":
            raise RescheduleRejected("Сначала дождитесь проверки отмен на время перерыва, затем повторите перенос.")

    def _save(self, chat_id, data):
        with self.db.get_session() as session:
            row = self._row(session, chat_id, data)
            row.payload = json.dumps(data, ensure_ascii=False)
            session.commit()

    async def start(self, chat_id, source, slot, *, validate_before_write=None, booked_by_admin=None, expected_client=None):
        if booked_by_admin is not None:
            from .admin_booking import _local_state
            from .admin_client_actions import _expected
            _expected(expected_client, chat_id)
            _local_state(self.db, booked_by_admin, chat_id, expected_client)
        if self.pending(chat_id):
            raise RescheduleRejected("Предыдущий перенос ещё проверяется. Дождитесь результата.")
        with self.db.get_session() as session:
            self._ensure_pause_settled(session, chat_id)
        current = await calendar.get_event(source.get("id", ""))
        if (not future_owned(current, chat_id) or not source.get("etag")
                or current["etag"] != source["etag"]):
            raise RescheduleRejected("Старая запись изменилась. Откройте «Мои записи» заново.")
        if not suitable_slot(current, slot):
            raise RescheduleRejected("Это время больше не подходит для переноса. Выберите другой слот.")
        self.absences.ensure_available(slot.get("start_obj"), slot.get("end_obj"))
        target = await calendar.get_event(slot["event_id"])
        free = {"summary": settings.FREE_SLOT_SUMMARY, "start": slot["start_obj"], "end": slot["end_obj"]}
        if not _matches(target, free) or target.get("etag") != slot["etag"] or private(target).get("telegram_chat_id"):
            raise RescheduleRejected("Новое время уже занято или изменилось. Старая запись сохранена.")
        from . import meeting_history
        await meeting_history.reconcile_pending_event(self.db, target["id"])
        # Even malformed duplicate free events must not let a client overlap another appointment.
        new_start, new_end = interval(target)
        for other in await calendar.get_raw_user_appointments(chat_id):
            times = interval(other)
            if (other.get("id") != current["id"] and times
                    and times[0] < new_end and new_start < times[1]):
                raise RescheduleRejected("На это время у вас уже есть другая запись.")
        operation = secrets.token_hex(16)
        booking = {"summary": current["summary"], "description": current.get("description", ""),
                   "colorId": BOOKING_COLOR_ID,
                   "start": deepcopy(target["start"]), "end": deepcopy(target["end"]),
                   "extendedProperties": {"private": {"telegram_chat_id": str(chat_id),
                       "booking_origin": "manual", "reschedule_id": operation,
                       FREE_COLOR_PROPERTY: remember_free_color(target.get("colorId"))}}}
        released = _free_body(current)
        released["extendedProperties"] = {"private": {"reschedule_release": operation}}
        source_snapshot = {key: deepcopy(current[key]) for key in (
            "id", "etag", "summary", "start", "end", "extendedProperties",
        ) if key in current}
        data = {"phase": "claim", "operation": operation, "source": source_snapshot,
                "source_fingerprint": _fingerprint(current),
                "target": {"id": target["id"], "etag": target["etag"]},
                "free_target": _free_body(target), "booking": booking, "released": released,
                "skip": None, "skip_created": False}
        if booked_by_admin is not None:
            data.update(admin_actor=booked_by_admin, admin_client=deepcopy(expected_client))
        # Unique chat_id also prevents two start calls from recording competing moves.
        if validate_before_write is not None:
            validate_before_write()
        with self.db.get_session() as session:
            self._ensure_pause_settled(session, chat_id)
            if booked_by_admin is None:
                booking_policy.check_client_changes(session, chat_id)
            self._prepare_history(chat_id, data, session)
            session.add(PendingReschedule(chat_id=chat_id, payload=json.dumps(data, ensure_ascii=False)))
            session.commit()
        return await self.resume(chat_id)

    def _prepare_history(self, chat_id, data, session):
        from . import meeting_history
        return meeting_history.prepare(
            self.db, f"reschedule:{data['operation']}", chat_id, "rescheduled",
            before=data["source"], after={**data["booking"], "id": data["target"]["id"]},
            actor="therapist" if "admin_actor" in data else "client",
            actor_id=data.get("admin_actor", chat_id),
            recurring=private(data["source"]).get("booking_origin") == "recurring",
            session=session,
        )

    def _prepare_release(self, chat_id, data):
        """The skip and phase become durable together, before the old slot is freed."""
        old_start = interval(data["source"])[0]
        with self.db.get_session() as session:
            row = self._row(session, chat_id, data)
            rule = session.query(RecurringBooking).filter_by(chat_id=chat_id).one_or_none()
            source_rule = private(data["source"]).get("recurring_subscription_id")
            if (rule and (source_rule is None or source_rule == str(rule.id))
                    and matches_occurrence(rule, old_start.date(), old_start.strftime("%H:%M"))):
                key = (rule.id, old_start.date().isoformat())
                data["skip"] = list(key)
                if session.get(RecurringBookingSkip, key) is None:
                    session.add(RecurringBookingSkip(subscription_id=key[0], target_date=key[1]))
                    data["skip_created"] = True
            data["phase"] = "release"
            row.payload = json.dumps(data, ensure_ascii=False)
            session.commit()

    def _finish(self, chat_id, data, success):
        result = self._result(data, "success" if success else "unchanged")
        with self.db.get_session() as session:
            row = self._row(session, chat_id, data)
            from . import meeting_history
            history_operation = self._prepare_history(chat_id, data, session)
            if success:
                meeting_history.finish(self.db, history_operation, session=session)
            else:
                meeting_history.abort(self.db, history_operation, session=session)
            if not success and data["skip_created"]:
                skip = session.get(RecurringBookingSkip, tuple(data["skip"]))
                if skip:
                    session.delete(skip)
            if success:
                session.query(SentReminder).filter_by(event_id=data["target"]["id"]).delete(synchronize_session=False)
                from .appointment_history import record
                record(session, chat_id, "rescheduled", data["operation"], event_id=data["target"]["id"],
                       old_start=interval(data["source"])[0].isoformat(), new_start=interval(data["booking"])[0].isoformat())
            if self.notifications is not None:
                from .reschedule_notifications import enqueue_reschedule
                enqueue_reschedule(self.notifications, chat_id, result, session=session)
            session.delete(row)
            session.commit()
        return result

    @staticmethod
    def _result(data, status):
        return RescheduleResult(status, _label(data["source"]), _label(data["booking"]),
                                data["source"]["summary"], f"reschedule:{data['operation']}:{status}")

    def _review(self, chat_id, data):
        data["phase"] = "review"
        result = self._result(data, "review")
        with self.db.get_session() as session:
            self._row(session, chat_id, data).payload = json.dumps(data, ensure_ascii=False)
            if self.notifications is not None:
                from .reschedule_notifications import enqueue_reschedule
                enqueue_reschedule(self.notifications, chat_id, result, session=session)
            session.commit()
        logger.error("Reschedule requires review: operation=%s", data["operation"])
        return result

    async def resume(self, chat_id):
        data = self.pending(chat_id)
        if not data:
            return None
        if data["phase"] == "review":
            return self._result(data, "review")
        try:
            return await self._advance(chat_id, data)
        except calendar.CalendarServiceError:
            # Do not roll back a write whose result is unknown. Recovery reads both events.
            logger.warning("Calendar unavailable during reschedule: operation=%s", data["operation"])
            return self._result(data, "pending")

    async def _advance(self, chat_id, data):
        source = await calendar.get_event(data["source"]["id"])
        target = await calendar.get_event(data["target"]["id"])
        if data["phase"] == "claim":
            if not _matches(target, data["booking"]):
                if private(target).get("reschedule_id") == data["operation"]:
                    return self._review(chat_id, data)
                # A claim may only be retried against the original free event/version.
                if (not target or target.get("etag") != data["target"]["etag"]
                        or not _matches(target, data["free_target"])
                        or not future_owned(source, chat_id) or source["etag"] != data["source"]["etag"]
                        or interval(target)[0] < dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(hours=BOOKING_LEAD_TIME_HOURS)):
                    return self._finish(chat_id, data, False)
                from .therapist_absences import TherapistUnavailableError
                async with self.absences.operation_lock:
                    if not self._admin_claim_allowed(chat_id, data):
                        return self._finish(chat_id, data, False)
                    try:
                        self.absences.ensure_available(target["start"], target["end"])
                    except TherapistUnavailableError:
                        # Only the original untouched free target reaches here:
                        # preserve the source and finish without a Calendar PUT.
                        return self._finish(chat_id, data, False)

                    def validate_claim():
                        _require_future_events(source, target)
                        if (not self._admin_claim_allowed(chat_id, data)
                                or interval(target)[0] < dt.datetime.now(DEFAULT_TIMEZONE) + dt.timedelta(hours=BOOKING_LEAD_TIME_HOURS)):
                            raise RescheduleRejected("Новое время больше не доступно для переноса.")
                        self.absences.ensure_available(target["start"], target["end"])

                    try:
                        await calendar.update_event(target["id"], data["booking"], expected_etag=target["etag"],
                                                    before_write=validate_claim)
                    except (RescheduleRejected, TherapistUnavailableError):
                        # The callback failed before any PUT; the old meeting is intact.
                        return self._finish(chat_id, data, False)
                target = await calendar.get_event(target["id"])
                if not _matches(target, data["booking"]):
                    return self._review(chat_id, data)
            data["claimed_fingerprint"] = _fingerprint(target)
            self._prepare_release(chat_id, data)
            source = await calendar.get_event(data["source"]["id"])

        if data["phase"] == "release":
            if not _matches(target, data["booking"]):
                return self._review(chat_id, data)
            if _matches(source, data["released"]):
                return self._finish(chat_id, data, True)
            if min(interval(data["source"])[0], interval(data["booking"])[0]) <= dt.datetime.now(DEFAULT_TIMEZONE):
                # A long outage must not silently change a meeting that has already started.
                return self._review(chat_id, data)
            if (owned(source, chat_id) and source.get("etag")
                    and _fingerprint(source) == data["source_fingerprint"]):
                # The new booking has been read back successfully; only now release the old one.
                try:
                    await calendar.update_event(source["id"], data["released"], expected_etag=source["etag"],
                                                before_write=lambda: _require_future_events(data["source"], data["booking"]))
                except RescheduleRejected:
                    return self._review(chat_id, data)
                return self._finish(chat_id, data, True)
            if owned(source, chat_id):
                data["phase"] = "rollback"
                self._save(chat_id, data)
            else:
                return self._review(chat_id, data)

        if data["phase"] == "rollback":
            if not owned(source, chat_id):
                return self._review(chat_id, data)
            rollback = deepcopy(data["free_target"])
            rollback["extendedProperties"] = {"private": {"reschedule_rollback": data["operation"]}}
            if _matches(target, rollback):
                return self._finish(chat_id, data, False)
            if not _matches(target, data["booking"]):
                return self._review(chat_id, data)
            if (not future_owned(source, chat_id)
                    or min(interval(data["source"])[0], interval(data["booking"])[0]) <= dt.datetime.now(DEFAULT_TIMEZONE)):
                # A persisted rollback may recover much later than release.
                # Do not erase a started meeting or the only valid future one;
                # an already applied rollback above needs no Calendar write.
                return self._review(chat_id, data)
            if _fingerprint(target) != data["claimed_fingerprint"]:
                return self._review(chat_id, data)
            try:
                await calendar.update_event(target["id"], rollback, expected_etag=target["etag"],
                                            before_write=lambda: _require_future_events(data["source"], data["booking"]))
            except RescheduleRejected:
                return self._review(chat_id, data)
            return self._finish(chat_id, data, False)
        raise RuntimeError("Unknown reschedule phase")

    def _admin_claim_allowed(self, chat_id, data):
        """Persisted on-behalf authority, rechecked after I/O and on recovery."""
        if "admin_actor" not in data:
            return True
        actor, expected = data["admin_actor"], data.get("admin_client")
        if type(actor) is not int or actor not in settings.ADMIN_IDS or not isinstance(expected, dict):
            return False
        with self.db.get_session() as session:
            client = session.get(Client, chat_id)
            pause = session.get(RecurringPause, chat_id)
            return bool(client is not None and session.get(BlockedUser, chat_id) is None
                        and (pause is None or pause.phase == "active")
                        and {name: getattr(client, name) for name in (
                            "chat_id", "name", "telegram_contact", "reminder_hours",
                        )} == expected)
