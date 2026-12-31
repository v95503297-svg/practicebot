"""Recover a rule replacement by securing its first meeting before any release."""

import datetime as dt
import hashlib
import json
import logging
import secrets
from copy import deepcopy

from sqlalchemy.exc import SQLAlchemyError

from . import booking_policy, meeting_history
from . import google_calendar_services as calendar
from .calendar_colors import BOOKING_COLOR_ID, FREE_COLOR_PROPERTY, remember_free_color
from .config import DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD, settings
from .database_models import BlockedUser, Client, MeetingHistoryProfile, PendingRecurringOperation, PendingReschedule, SentReminder
from .recurrence import format_schedule, matches_occurrence, recurring_times, rule_from_snapshot, rule_snapshot, schedule_signature
from .recurring_reservations import other_recurring_times
from .repositories import DatabaseOperationError, RecurringBookingRepository, ensure_pause_settled
from .rescheduling import _fingerprint, _free_body, _matches, future_owned, interval, owned, private
from .services import BookingLimitReachedError, _validate_booking_time
from .therapist_absences import TherapistAbsenceService, TherapistUnavailableError


logger = logging.getLogger(__name__)
CLAIM_PROPERTY = "recurring_replace_claim"
RELEASE_PROPERTY = "recurring_replace_release"
MAX_REPLACEMENT_SOURCES = 128
RULE_FIELDS = {"day_of_week", "time", "interval_weeks", "anchor_date", "second_day_of_week", "second_time"}


def _text_identity(value):
    return isinstance(value, str) and 0 < len(value) <= 1024


def _hex_identity(value, length):
    return isinstance(value, str) and len(value) == length and all(character in "0123456789abcdef" for character in value)


def _admin_profile_matches(session, chat_id, actor, generation, name, contact):
    if type(actor) is not int or actor not in settings.ADMIN_IDS or not _hex_identity(generation, 32):
        return False
    return session.query(Client.chat_id).join(MeetingHistoryProfile, MeetingHistoryProfile.chat_id == Client.chat_id).filter(
        Client.chat_id == chat_id, Client.name == name, Client.telegram_contact == contact,
        MeetingHistoryProfile.generation == generation).first() is not None


def _validate_payload(data, chat_id):
    """Validate every persisted input before recovery performs a Calendar read."""
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or type(data.get("chat_id")) is not int or data["chat_id"] != chat_id
            or not _hex_identity(data.get("operation"), 32)
            or data.get("phase") not in ("claim", "release", "review")
            or not isinstance(data.get("sources"), list) or len(data["sources"]) > MAX_REPLACEMENT_SOURCES
            or not isinstance(data.get("old_rule"), list)
            or not isinstance(data.get("new_rule"), dict) or set(data["new_rule"]) != RULE_FIELDS
            or type(data.get("schedule_changed")) is not bool
            or type(data.get("subscription_id")) is not int or data["subscription_id"] < 0
            or not isinstance(data.get("user_name"), str) or not data["user_name"]
            or not (data.get("telegram_contact") is None or isinstance(data["telegram_contact"], str))):
        raise ValueError("Invalid replacement envelope")
    signature = schedule_signature(data["new_rule"])
    old_rule = data["old_rule"]
    if old_rule:
        rule_from_snapshot(old_rule)
        if type(old_rule[0]) is not int or old_rule[0] <= 0 or data["subscription_id"] != old_rule[0]:
            raise ValueError("Invalid previous rule identity")
    if (data["schedule_changed"] != bool(old_rule and tuple(old_rule[1:]) != signature)
            or (not data["schedule_changed"] and data["sources"])
            or (data["phase"] == "claim" and not old_rule and data["subscription_id"] != 0)
            or (data["phase"] == "release" and data["subscription_id"] <= 0)
            or (data["phase"] == "release" and not _hex_identity(data.get("claimed_fingerprint"), 64))
            or ("claimed_fingerprint" in data and not _hex_identity(data["claimed_fingerprint"], 64))):
        raise ValueError("Invalid replacement rule state")

    target, slot, booking = data["target"], data["slot"], data["booking"]
    target_times = interval(target)
    if (not _text_identity(target.get("id")) or not _text_identity(target.get("etag"))
            or target.get("status") == "cancelled" or target.get("summary") != settings.FREE_SLOT_SUMMARY
            or private(target).get("telegram_chat_id") or target_times is None
            or not isinstance(slot, dict) or slot.get("event_id") != target["id"]
            or slot.get("etag") != target["etag"]
            or interval({"start": slot["start_obj"], "end": slot["end_obj"]}) != target_times
            or ("time_str" in slot and slot["time_str"] != target_times[0].strftime("%H:%M"))
            or not matches_occurrence(data["new_rule"], target_times[0].date(), target_times[0].strftime("%H:%M"))
            or data["free_target"] != _free_body(target)):
        raise ValueError("Invalid replacement selection")
    expected_booking = {
        "summary": f"Клиент записан ({data['user_name']})", "colorId": BOOKING_COLOR_ID,
        "description": f"Имя клиента: {data['user_name']}\nTelegram: {data['telegram_contact'] or 'не указан'}",
        "start": target["start"], "end": target["end"],
        "extendedProperties": {"private": {"telegram_chat_id": str(chat_id), "booking_origin": "manual",
            CLAIM_PROPERTY: data["operation"], FREE_COLOR_PROPERTY: remember_free_color(target.get("colorId"))}},
    }
    if "admin_actor" in data or "admin_generation" in data:
        actor = data.get("admin_actor")
        if type(actor) is not int or not 0 < actor < 2**63 or not _hex_identity(data.get("admin_generation"), 32):
            raise ValueError("Invalid admin booking identity")
        expected_booking["extendedProperties"]["private"]["booked_by_admin"] = str(actor)
    if booking != expected_booking:
        raise ValueError("Invalid replacement booking")

    for source in data["sources"]:
        event = source["event"]
        expected_release = _free_body(event)
        expected_release["extendedProperties"] = {"private": {RELEASE_PROPERTY: data["operation"]}}
        if (not owned(event, chat_id) or not _text_identity(event.get("id")) or not _text_identity(event.get("etag"))
                or interval(event) is None or event["id"] == target["id"]
                or private(event).get("booking_origin") != "recurring"
                or private(event).get("recurring_subscription_id") != str(old_rule[0])
                or not _hex_identity(source["fingerprint"], 64) or _fingerprint(event) != source["fingerprint"]
                or source["released"] != expected_release):
            raise ValueError("Invalid replacement source")
    source_ids = [source["event"]["id"] for source in data["sources"]]
    released_ids = data["released_ids"]
    if (not isinstance(released_ids, list) or len(released_ids) > len(source_ids)
            or not all(_text_identity(key) for key in released_ids)
            or len(set(source_ids)) != len(source_ids) or len(set(released_ids)) != len(released_ids)
            or not set(released_ids).issubset(source_ids) or (data["phase"] == "claim" and released_ids)):
        raise ValueError("Invalid replacement progress")
    reserved = data["reserved_intervals"]
    events = [target, *(source["event"] for source in data["sources"])]
    if "admin_actor" in data and data["new_rule"]["second_day_of_week"] is not None:
        second = data["second_target"]
        times = interval(second)
        if (set(second) != {"id", "etag", "start", "end"} or second["id"] == target["id"]
                or not _text_identity(second["id"]) or not _text_identity(second["etag"]) or times is None
                or not 1 <= (times[0].date() - target_times[0].date()).days <= 6
                or times[0].weekday() != data["new_rule"]["second_day_of_week"]
                or times[0].strftime("%H:%M") != data["new_rule"]["second_time"]):
            raise ValueError("Invalid second recurring selection")
        events.append(second)
    elif "second_target" in data:
        raise ValueError("Unexpected second recurring selection")
    if (not isinstance(reserved, list) or len(reserved) != len(events)
            or any(not isinstance(item, dict) or set(item) != {"start", "end"}
                   or interval(item) != interval(event) for item, event in zip(reserved, events))):
        raise ValueError("Invalid replacement reservations")


class RecurringRuleReplacementService:
    """Caller holds the scheduler's recurring and client's operation locks."""

    def __init__(self, db, booking_service):
        self.db = db
        self.booking_service = booking_service
        self.notifications = getattr(booking_service, "notifications", None)
        self.absences = getattr(booking_service, "absences", None) or (TherapistAbsenceService(db) if db is not None else None)

    def pending(self, chat_id):
        with self.db.get_session() as session:
            row = session.get(PendingRecurringOperation, chat_id)
            if row is None or row.kind != "replacement":
                return None
            try:
                data = json.loads(row.payload)
                _validate_payload(data, chat_id)
                return data
            except (ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
                raise DatabaseOperationError("Журнал замены расписания повреждён; нужна проверка терапевтом.") from error

    def pending_ids(self):
        with self.db.get_session() as session:
            return [row[0] for row in session.query(PendingRecurringOperation.chat_id).filter_by(kind="replacement")]

    def _row(self, session, chat_id, data):
        row = session.get(PendingRecurringOperation, chat_id)
        if (row is None or row.kind != "replacement"
                or json.loads(row.payload).get("operation") != data["operation"]):
            raise DatabaseOperationError("Журнал замены расписания изменился.")
        return row

    def _current(self, session, chat_id, operation=None):
        ensure_pause_settled(session, chat_id, operation=operation)
        if (session.get(Client, chat_id) is None or session.get(BlockedUser, chat_id) is not None
                or session.get(PendingReschedule, chat_id) is not None):
            raise DatabaseOperationError("Сначала дождитесь проверки предыдущей операции с записями.")
        return RecurringBookingRepository(session).get_by_chat_id(chat_id)

    async def start(
            self, chat_id, day_of_week, time, user_name, telegram_contact, slot_info,
            expected_rule=None, *, interval_weeks=1, anchor_date=None,
            second_day_of_week=None, second_time=None, second_slot_info=None,
            booked_by_admin=None, profile_generation=None,
    ):
        from .scheduler_recurring import RecurringRuleChangedError

        new_rule = dict(day_of_week=day_of_week, time=time, interval_weeks=interval_weeks,
                        anchor_date=anchor_date, second_day_of_week=second_day_of_week,
                        second_time=second_time)
        signature = schedule_signature(new_rule)
        with self.db.get_session() as session:
            if booked_by_admin is not None and not _admin_profile_matches(
                    session, chat_id, booked_by_admin, profile_generation, user_name, telegram_contact):
                raise calendar.CalendarConflictError("Профиль клиента или права администратора изменились.")
            old_rule = rule_snapshot(self._current(session, chat_id))
        if expected_rule is not None and old_rule != tuple(expected_rule):
            raise RecurringRuleChangedError("Регулярное расписание уже изменилось.")
        if booked_by_admin is None:
            proof = await meeting_history.completed_session(self.db, chat_id, verify=True)
            if not proof:
                raise booking_policy.BookingRestricted(booking_policy.FIRST_SESSION_REQUIRED)
        changed = bool(old_rule and old_rule[1:] != signature)
        target = await self._selected_slot(slot_info, new_rule, booked_by_admin=booked_by_admin)
        await meeting_history.reconcile_pending_event(self.db, target["id"])
        if second_day_of_week is not None:
            secondary = await self._selected_slot(second_slot_info, new_rule, booked_by_admin=booked_by_admin)
            first_start, second_start = interval(target)[0], interval(secondary)[0]
            if (first_start.weekday() != day_of_week or first_start.strftime("%H:%M") != time
                    or second_start.weekday() != second_day_of_week
                    or second_start.strftime("%H:%M") != second_time
                    or not 1 <= (second_start.date() - first_start.date()).days <= 6):
                raise calendar.CalendarConflictError("Выберите два разных дня одной недели расписания.")

        existing = await calendar.get_raw_user_appointments(chat_id, days_ahead=MAX_MANUAL_BOOKING_DAYS_AHEAD)
        sources = []
        if changed:
            for event in existing:
                if (private(event).get("booking_origin") == "recurring"
                        and private(event).get("recurring_subscription_id") == str(old_rule[0])):
                    if len(sources) >= MAX_REPLACEMENT_SOURCES:
                        raise calendar.CalendarConflictError("Слишком много прежних записей; нужна проверка терапевтом.")
                    # Never turn an unverified, started or externally repurposed event into a free slot.
                    live = await calendar.get_event(event.get("id", ""))
                    if (not future_owned(live, chat_id)
                            or private(live).get("booking_origin") != "recurring"
                            or private(live).get("recurring_subscription_id") != str(old_rule[0])):
                        raise calendar.CalendarConflictError("Прежняя регулярная запись изменилась.")
                    sources.append({"event": live, "fingerprint": _fingerprint(live)})
        source_ids = {source["event"]["id"] for source in sources}
        retained = [event for event in existing if event.get("id") not in source_ids]
        if await self.booking_service.check_booking_limit(chat_id, retained, self_service=False):
            raise BookingLimitReachedError("Достигнут лимит активных записей.")
        selected_times = [interval(target)]
        if booked_by_admin is not None and second_day_of_week is not None:
            selected_times.append(interval(secondary))
        retained_times = [interval(event) for event in retained]
        if booked_by_admin is not None and None in retained_times:
            raise calendar.CalendarConflictError("Не удалось проверить время существующей записи.")
        if any(times and times[0] < end and start < times[1] for times in retained_times for start, end in selected_times):
            raise calendar.CalendarConflictError("На это время у вас уже есть другая запись.")

        operation = secrets.token_hex(16)
        booking = {"summary": f"Клиент записан ({user_name})", "colorId": BOOKING_COLOR_ID,
                   "description": f"Имя клиента: {user_name}\nTelegram: {telegram_contact or 'не указан'}",
                   "start": deepcopy(target["start"]), "end": deepcopy(target["end"]),
                   "extendedProperties": {"private": {"telegram_chat_id": str(chat_id),
                       "booking_origin": "manual", CLAIM_PROPERTY: operation,
                       FREE_COLOR_PROPERTY: remember_free_color(target.get("colorId"))}}}
        for source in sources:
            source["released"] = _free_body(source["event"])
            source["released"]["extendedProperties"] = {"private": {RELEASE_PROPERTY: operation}}
        data = {"version": 1, "chat_id": chat_id, "operation": operation, "phase": "claim", "old_rule": list(old_rule),
                "new_rule": new_rule, "schedule_changed": changed, "target": target,
                "free_target": _free_body(target), "booking": booking, "sources": sources,
                "slot": deepcopy(slot_info), "user_name": user_name, "telegram_contact": telegram_contact,
                "released_ids": [], "subscription_id": old_rule[0] if old_rule else 0,
                "reserved_intervals": [{"start": deepcopy(event["start"]), "end": deepcopy(event["end"])}
                                       for event in [target, *(source["event"] for source in sources)]]}
        if booked_by_admin is not None:
            booking["extendedProperties"]["private"]["booked_by_admin"] = str(booked_by_admin)
            data.update(admin_actor=booked_by_admin, admin_generation=profile_generation)
            if second_day_of_week is not None:
                data["second_target"] = {key: deepcopy(secondary[key]) for key in ("id", "etag", "start", "end")}
                data["reserved_intervals"].append({key: deepcopy(secondary[key]) for key in ("start", "end")})
        with self.db.get_session() as session:
            if rule_snapshot(self._current(session, chat_id)) != old_rule:
                raise RecurringRuleChangedError("Регулярное расписание уже изменилось.")
            if booked_by_admin is not None and not _admin_profile_matches(
                    session, chat_id, booked_by_admin, profile_generation, user_name, telegram_contact):
                raise calendar.CalendarConflictError("Профиль клиента или права администратора изменились.")
            if recurring_times(new_rule) & other_recurring_times(session, chat_id):
                raise calendar.CalendarConflictError("Это регулярное время уже закреплено за другим клиентом.")
            if booked_by_admin is None:
                booking_policy.check_client_changes(session, chat_id)
                if not meeting_history.still_completed(session, chat_id, proof):
                    raise booking_policy.BookingRestricted(booking_policy.FIRST_SESSION_REQUIRED)
            self._prepare_history(chat_id, data, session)
            session.add(PendingRecurringOperation(chat_id=chat_id, kind="replacement",
                                                 payload=json.dumps(data, ensure_ascii=False)))
            session.commit()
        return await self.resume(chat_id)

    def _prepare_history(self, chat_id, data, session):
        from . import meeting_history
        booking_operation = f"replacement:{data['operation']}:booked"
        meeting_history.prepare(
            self.db, booking_operation, chat_id, "booked",
            after={**data["booking"], "id": data["target"]["id"]},
            actor="therapist" if "admin_actor" in data else "client", actor_id=data.get("admin_actor", chat_id),
            recurring=True, session=session,
        )
        for source in data["sources"]:
            self._prepare_source_history(chat_id, data, source, session)
        return booking_operation

    def _prepare_source_history(self, chat_id, data, source, session):
        from . import meeting_history
        event = source["event"]
        return meeting_history.prepare(
            self.db, self._source_history_operation(data, event["id"]), chat_id, "cancelled",
            before=event, actor="therapist" if "admin_actor" in data else "client", actor_id=data.get("admin_actor", chat_id),
            reason="Изменение регулярного расписания", recurring=True, session=session,
        )

    @staticmethod
    def _source_history_operation(data, event_id):
        digest = hashlib.sha256(event_id.encode()).hexdigest()
        return f"replacement:{data['operation']}:cancelled:{digest}"

    async def _selected_slot(self, slot, rule, *, booked_by_admin=None):
        if not isinstance(slot, dict) or not all(slot.get(key) for key in ("event_id", "etag", "start_obj", "end_obj")):
            raise calendar.CalendarConflictError("Обновите выбранное время.")
        _validate_booking_time(slot["start_obj"], slot["end_obj"], booked_by_admin=booked_by_admin)
        self.absences.ensure_available(slot["start_obj"], slot["end_obj"])
        event = await calendar.get_event(slot["event_id"])
        free = {"summary": settings.FREE_SLOT_SUMMARY, "start": slot["start_obj"], "end": slot["end_obj"]}
        if (not _matches(event, free) or event.get("etag") != slot["etag"]
                or private(event).get("telegram_chat_id")):
            raise calendar.CalendarConflictError("Выбранное время уже изменилось или занято.")
        start = interval(event)[0].astimezone(DEFAULT_TIMEZONE)
        if (not matches_occurrence(rule, start.date(), start.strftime("%H:%M"))
                or not 0 <= (start.date() - dt.datetime.now(DEFAULT_TIMEZONE).date()).days < MAX_MANUAL_BOOKING_DAYS_AHEAD):
            raise calendar.CalendarConflictError("Выбранное время не соответствует расписанию.")
        return event

    def _result(self, data, status):
        from .scheduler_recurring import RecurringRuleReplacementResult

        key = (self.booking_service.booking_client_notification_key(data["slot"])
               if status == "success" else f"recurringreplacement:{data['operation']}:{status}:client")
        return RecurringRuleReplacementResult(
            data["subscription_id"], data["schedule_changed"], len(data["released_ids"]),
            status=status, notification_key=key if status != "pending" else "",
        )

    def _message(self, data, status):
        if status == "success":
            from .booking_presentation import booking_timezone_label

            first = interval(data["booking"])[0].astimezone(DEFAULT_TIMEZONE).strftime("%d.%m.%Y в %H:%M")
            heading = "Для вас настроена регулярная запись" if "admin_actor" in data else "Регулярная запись настроена"
            return (f"✅ {heading}\n\nПервая встреча: {first}.\n\n"
                    f"{format_schedule(data['new_rule'])}\n\n"
                    "Следующие встречи будут добавляться автоматически при наличии свободных слотов. "
                    "Подтверждённые встречи смотрите в разделе «Мои записи».\n\n"
                    + booking_timezone_label())
        if status == "unchanged":
            return "Замена расписания не выполнена. Бот сохранил прежнее правило и не отменял старые встречи."
        return ("Во время замены расписания календарь изменился. Нужна проверка терапевтом; "
                "повторять замену пока не нужно. Уточните время встреч у терапевта.")

    def _enqueue(self, session, chat_id, data, status):
        if self.notifications is None:
            return
        from .bot_keyboards import main_menu_keyboard

        self.notifications.enqueue(self._result(data, status).notification_key, chat_id,
                                   self._message(data, status), subject_id=chat_id,
                                   session=session, reply_markup=main_menu_keyboard(chat_id))
        if status == "success" and data["schedule_changed"] and settings.NOTIFY_USER_ID:
            self.notifications.enqueue(
                f"recurringreplacement:{data['operation']}:success:admin", settings.NOTIFY_USER_ID,
                "🔁 Регулярное расписание изменено\n\n"
                f"Клиент: {data['user_name']} (ID: {chat_id})\n\n"
                f"Было:\n{format_schedule(rule_from_snapshot(data['old_rule']))}\n\n"
                f"Стало:\n{format_schedule(data['new_rule'])}\n\n"
                f"Отменено автоматических встреч прежнего расписания: {len(data['released_ids'])}.\n"
                "Разовые встречи бот не отменял.",
                subject_id=chat_id, session=session,
            )
        if status == "review" and settings.NOTIFY_USER_ID:
            self.notifications.enqueue(
                f"recurringreplacement:{data['operation']}:review:admin", settings.NOTIFY_USER_ID,
                f"⚠️ Проверьте замену регулярного расписания клиента {chat_id}. "
                "Календарь изменился извне. Не удаляйте журнал до проверки первой и прежних встреч.",
                subject_id=chat_id, session=session,
            )

    def _review(self, chat_id, data):
        data["phase"] = "review"
        with self.db.get_session() as session:
            self._row(session, chat_id, data).payload = json.dumps(data, ensure_ascii=False)
            self._enqueue(session, chat_id, data, "review")
            session.commit()
        logger.error("Recurring replacement requires review: operation=%s", data["operation"])
        return self._result(data, "review")

    def _commit_rule(self, chat_id, data):
        with self.db.get_session() as session:
            row = self._row(session, chat_id, data)
            current = self._current(session, chat_id, data["operation"])
            if rule_snapshot(current) != tuple(data["old_rule"]):
                raise DatabaseOperationError("Регулярное расписание изменилось во время замены.")
            rule = RecurringBookingRepository(session).create_or_update(
                chat_id, **data["new_rule"], operation=data["operation"], commit=False,
            )
            data.update(subscription_id=rule.id, phase="release")
            from . import meeting_history
            meeting_history.finish(self.db, self._prepare_history(chat_id, data, session), session=session)
            row.payload = json.dumps(data, ensure_ascii=False)
            session.commit()

    def _finish(self, chat_id, data, success):
        status = "success" if success else "unchanged"
        if success:
            # This idempotent helper owns first-booking shortcut bookkeeping. The
            # intent remains until the subsequent transaction commits, so a
            # crash retries its original booking identity without losing alerts.
            from .first_booking import enqueue_confirmed_booking

            enqueue_confirmed_booking(
                self.db, self.notifications, chat_id,
                self.booking_service.booking_notification_key(data["slot"]),
                self.booking_service._booking_notification_text(
                    chat_id, data["user_name"], data["telegram_contact"], data["slot"],
                ), settings.NOTIFY_USER_ID,
                history_identity=f"{data['slot']['event_id']}:{data['slot']['etag']}",
            )
        with self.db.get_session() as session:
            row = self._row(session, chat_id, data)
            from . import meeting_history
            booking_operation = self._prepare_history(chat_id, data, session)
            operation_ids = [booking_operation, *(
                self._source_history_operation(data, source["event"]["id"])
                for source in data["sources"]
            )]
            for operation_id in operation_ids:
                if success:
                    meeting_history.finish(self.db, operation_id, session=session)
                else:
                    meeting_history.abort(self.db, operation_id, session=session)
            if success:
                from .appointment_history import record

                session.query(SentReminder).filter_by(event_id=data["target"]["id"], chat_id=chat_id).delete(synchronize_session=False)
                record(session, chat_id, "booked", f"{data['slot']['event_id']}:{data['slot']['etag']}",
                       event_id=data["target"]["id"], new_start=data["booking"]["start"]["dateTime"])
                for source in data["sources"]:
                    event = source["event"]
                    record(session, chat_id, "cancelled", f"{event['id']}:{event['etag']}",
                           event_id=event["id"], old_start=event["start"]["dateTime"])
            self._enqueue(session, chat_id, data, status)
            session.delete(row)
            session.commit()
        return self._result(data, status)

    async def resume(self, chat_id):
        data = self.pending(chat_id)
        if data is None:
            return None
        if data["phase"] == "review":
            return self._result(data, "review")
        try:
            return await self._advance(chat_id, data)
        except (calendar.CalendarServiceError, SQLAlchemyError, DatabaseOperationError) as error:
            # Never compensate an ambiguous write, or repeat an already applied
            # claim merely because a subsequent local transaction failed.
            logger.warning("Recurring replacement pending: operation=%s error_type=%s",
                           data["operation"], type(error).__name__)
            return self._result(data, "pending")
        finally:
            self.booking_service._invalidate_appointment_batches(chat_id)

    def _admin_allowed(self, session, chat_id, data):
        return "admin_actor" not in data or _admin_profile_matches(session, chat_id, data["admin_actor"],
            data["admin_generation"], data["user_name"], data["telegram_contact"])

    def _claim_allowed(self, chat_id, data):
        with self.db.get_session() as session:
            self._row(session, chat_id, data)
            if not self._admin_allowed(session, chat_id, data):
                return False
            return rule_snapshot(self._current(session, chat_id, data["operation"])) == tuple(data["old_rule"])

    async def _advance(self, chat_id, data):
        target = await calendar.get_event(data["target"]["id"])
        if data["phase"] == "claim":
            if not _matches(target, data["booking"]):
                if private(target).get(CLAIM_PROPERTY) == data["operation"]:
                    return self._review(chat_id, data)
                if (not target or target.get("etag") != data["target"]["etag"]
                        or _fingerprint(target) != _fingerprint(data["target"])):
                    return self._finish(chat_id, data, False)
                if not self._claim_allowed(chat_id, data):
                    return self._review(chat_id, data)
                for source in data["sources"]:
                    live = await calendar.get_event(source["event"]["id"])
                    if not future_owned(live, chat_id) or _fingerprint(live) != source["fingerprint"]:
                        return self._finish(chat_id, data, False)
                second = data.get("second_target")
                if second:
                    event = await calendar.get_event(second["id"])
                    if (not _matches(event, {**second, "summary": settings.FREE_SLOT_SUMMARY})
                            or event.get("etag") != second["etag"] or private(event).get("telegram_chat_id")):
                        return self._finish(chat_id, data, False)

                def validate():
                    _validate_booking_time(target["start"], target["end"], booked_by_admin=data.get("admin_actor"))
                    if any(interval(source["event"])[0] <= dt.datetime.now(DEFAULT_TIMEZONE)
                           for source in data["sources"]):
                        raise calendar.CalendarConflictError("Прежняя встреча уже началась.")
                    if not self._claim_allowed(chat_id, data):
                        raise calendar.CalendarConflictError("Регулярное расписание изменилось.")
                    self.absences.ensure_available(target["start"], target["end"])
                    if second:
                        self.absences.ensure_available(second["start"], second["end"])

                try:
                    async with self.absences.operation_lock:
                        try:
                            validate()
                        except calendar.CalendarConflictError:
                            return self._finish(chat_id, data, False)
                        await calendar.update_event(target["id"], data["booking"],
                                                    expected_etag=target["etag"], before_write=validate)
                except TherapistUnavailableError:
                    return self._finish(chat_id, data, False)
                target = await calendar.get_event(target["id"])
                if not _matches(target, data["booking"]):
                    return self._review(chat_id, data)
            if not self._claim_allowed(chat_id, data):
                return self._review(chat_id, data)
            now = dt.datetime.now(DEFAULT_TIMEZONE)
            if (interval(target)[0] <= now
                    or any(interval(source["event"])[0] <= now for source in data["sources"])):
                return self._review(chat_id, data)
            data["claimed_fingerprint"] = _fingerprint(target)
            self._commit_rule(chat_id, data)

        if data["phase"] == "release":
            if (not _matches(target, data["booking"])
                    or _fingerprint(target) != data["claimed_fingerprint"]):
                return self._review(chat_id, data)
            with self.db.get_session() as session:
                self._row(session, chat_id, data)
                current = self._current(session, chat_id, data["operation"])
                current_matches = bool(self._admin_allowed(session, chat_id, data) and current and current.id == data["subscription_id"]
                                       and schedule_signature(current) == schedule_signature(data["new_rule"]))
            if not current_matches:
                return self._review(chat_id, data)
            for source in data["sources"]:
                event_id = source["event"]["id"]
                # A durably verified release is finished even when somebody has
                # since booked that slot. Never re-read it as our appointment.
                if event_id in data["released_ids"]:
                    continue
                live = await calendar.get_event(event_id)
                if not (_matches(live, source["released"]) and not private(live).get("telegram_chat_id")):
                    target = await calendar.get_event(data["target"]["id"])
                    if (not _matches(target, data["booking"]) or not future_owned(target, chat_id)
                            or _fingerprint(target) != data["claimed_fingerprint"]
                            or not future_owned(live, chat_id) or _fingerprint(live) != source["fingerprint"]):
                        return self._review(chat_id, data)

                    def validate_release():
                        if "admin_actor" in data:
                            with self.db.get_session() as session:
                                if not self._admin_allowed(session, chat_id, data):
                                    raise calendar.CalendarConflictError("Профиль клиента или права администратора изменились.")
                        if (interval(source["event"])[0] <= dt.datetime.now(DEFAULT_TIMEZONE)
                                or interval(data["booking"])[0] <= dt.datetime.now(DEFAULT_TIMEZONE)):
                            raise calendar.CalendarConflictError("Встреча уже началась, нужна проверка замены.")

                    await calendar.update_event(event_id, source["released"], expected_etag=live["etag"],
                                                before_write=validate_release)
                    live = await calendar.get_event(event_id)
                    if not _matches(live, source["released"]):
                        return self._review(chat_id, data)
                if event_id not in data["released_ids"]:
                    data["released_ids"].append(event_id)
                    with self.db.get_session() as session:
                        from . import meeting_history
                        self._prepare_source_history(chat_id, data, source, session)
                        meeting_history.finish(
                            self.db, self._source_history_operation(data, event_id), session=session,
                        )
                        self._row(session, chat_id, data).payload = json.dumps(data, ensure_ascii=False)
                        session.commit()
            target = await calendar.get_event(data["target"]["id"])
            if (not _matches(target, data["booking"])
                    or _fingerprint(target) != data["claimed_fingerprint"]):
                return self._review(chat_id, data)
            return self._finish(chat_id, data, True)
        raise DatabaseOperationError("Неизвестная фаза замены регулярного расписания.")
