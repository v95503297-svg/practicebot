"""Durable date-bounded pauses; callers own the recurring and client locks.

A committed pause always precedes Calendar writes. Recovery never expands the
confirmed event list or adopts a new ETag. Changing/deleting a rule must delete
its pause under those same locks, including changes away and back to one time.
"""

import datetime as dt
import hashlib
import json
import uuid

from . import google_calendar_services as calendar
from .calendar_colors import restored_color
from .calendar_event_types import event_interval
from .config import DEFAULT_TIMEZONE, settings
from .database_models import BlockedUser, Client, RecurringBooking, RecurringPause
from .repositories import has_pending_booking_operation
from .recurrence import matches_occurrence, rule_from_snapshot, rule_snapshot


MAX_PAUSE_DAYS = 365
MAX_TARGETS = 128
RELEASE_BATCH_SIZE = 20
MAX_ATTEMPTS = 5


class PauseRejected(RuntimeError):
    """A safe, user-visible refusal before an unapproved Calendar mutation."""


def _now():
    return dt.datetime.now(DEFAULT_TIMEZONE)


def _value(rule, field):
    return rule.get(field) if isinstance(rule, dict) else getattr(rule, field, None)


def _stored_rule(row):
    """Old journals describe weekly rules; new journals bind the entire cadence."""
    legacy = (_value(row, "rule_id"), _value(row, "rule_day"), _value(row, "rule_time"))
    payload = json.loads(_value(row, "payload") or "{}")
    return tuple(payload.get("rule", legacy))


def _matches(row, rule):
    return _stored_rule(row) == rule_snapshot(rule)


def pause_for_date(session, rule, target_date):
    """Suppress this current rule's dates in [from_on, resume_on), in every phase."""
    row = session.get(RecurringPause, _value(rule, "chat_id"))
    return pause_matches(row, rule, target_date)


def pause_matches(row, rule, target_date):
    """Pure equivalent for joined, detached ORM/dict rule and pause snapshots."""
    if (row is None or _value(row, "chat_id") != _value(rule, "chat_id")
            or not _matches(row, rule)):
        return False
    try:
        first, resume = dt.date.fromisoformat(_value(row, "from_on")), dt.date.fromisoformat(_value(row, "resume_on"))
        return first <= target_date < resume
    except (ValueError, TypeError):
        # Corrupt persisted suppression must not cause new automatic bookings.
        return True


def _interval(event):
    interval = event_interval(event.get("start"), event.get("end"))
    return interval


def _iso(value):
    return value.astimezone(dt.timezone.utc).isoformat()


def _private(event):
    extended = event.get("extendedProperties") or {}
    private = extended.get("private") or {}
    return private if isinstance(private, dict) else {}


def _automatic(event, chat_id, rule):
    private = _private(event)
    interval = _interval(event)
    return bool(
        interval and event.get("status") != "cancelled"
        and str(private.get("telegram_chat_id")) == str(chat_id)
        and private.get("booking_origin") == "recurring"
        and str(private.get("recurring_subscription_id")) == str(rule[0])
        and "reschedule_id" not in private
        and matches_occurrence(rule_from_snapshot(rule), interval[0].date(), interval[0].strftime("%H:%M"))
        and interval[0].second == 0 and interval[0].microsecond == 0
    )


def _fingerprint(preview):
    fields = ("chat_id", "from_on", "resume_on", "rule", "targets", "preserved")
    encoded = json.dumps({key: preview[key] for key in fields}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class RecurringPauseService:
    def __init__(self, db, booking_service):
        self.db = db
        self.booking_service = booking_service

    @staticmethod
    def _rule(session, chat_id, *, allow_pending=False):
        if session.get(Client, chat_id) is None or session.get(BlockedUser, chat_id) is not None:
            raise PauseRejected("Пауза доступна только действующему профилю.")
        if not allow_pending and has_pending_booking_operation(session, chat_id):
            raise PauseRejected("Сначала завершите перенос или изменение регулярного расписания.")
        rule = session.query(RecurringBooking).filter_by(chat_id=chat_id).one_or_none()
        if rule is None:
            raise PauseRejected("Регулярное расписание не найдено.")
        return rule_snapshot(rule)

    @staticmethod
    def _result(row):
        payload = json.loads(row.payload)
        targets = [{key: target[key] for key in ("id", "start", "end", "status")}
                   for target in payload["targets"]]
        return {
            "operation": row.operation, "from_on": row.from_on, "resume_on": row.resume_on,
            "phase": row.phase, "is_active": row.from_on <= _now().date().isoformat() < row.resume_on,
            "rule": _stored_rule(row), "requested": len(targets),
            "cancelled": sum(item["status"] == "cancelled" for item in targets),
            "already_absent": sum(item["status"] == "already_absent" for item in targets),
            "remaining": sum(item["status"] == "pending" for item in targets),
            "review_count": sum(item["status"] == "review" for item in targets),
            "targets": targets, "preserved": payload.get("preserved", []),
        }

    def status(self, chat_id):
        with self.db.get_session() as session:
            row = session.get(RecurringPause, chat_id)
            return self._result(row) if row else None

    def pending_ids(self, *, after_id=None, limit=100):
        """Read one fresh bounded page, without loading private journal bodies."""
        with self.db.get_session() as session:
            query = session.query(RecurringPause.chat_id).filter(
                RecurringPause.phase == "releasing",
            )
            if after_id is not None:
                query = query.filter(RecurringPause.chat_id > after_id)
            return [chat_id for (chat_id,) in query.order_by(RecurringPause.chat_id).limit(
                max(0, min(int(limit), 100)),
            )]

    async def preview(self, chat_id, resume_on):
        now = _now()
        if type(resume_on) is not dt.date or not 1 <= (resume_on - now.date()).days <= MAX_PAUSE_DAYS:
            raise PauseRejected("Дата возобновления должна быть завтра или в пределах 365 дней.")
        with self.db.get_session() as session:
            rule = self._rule(session, chat_id)
            previous = session.get(RecurringPause, chat_id)
            if previous and previous.phase == "releasing":
                raise PauseRejected("Сначала завершите проверку сохранённой паузы.")
            if previous and previous.resume_on > now.date().isoformat():
                raise PauseRejected("Пауза уже действует. Новую можно задать после даты возобновления.")
        events = await calendar.get_raw_user_appointments(chat_id, days_ahead=(resume_on - now.date()).days + 1)
        targets, preserved = [], []
        for event in events:
            interval = _interval(event)
            private = _private(event)
            if str(private.get("telegram_chat_id")) != str(chat_id) or event.get("status") == "cancelled":
                continue
            if interval is None:
                if private.get("booking_origin") == "recurring":
                    raise PauseRejected("У автоматической записи повреждено время. Нужна проверка расписания.")
                continue
            if interval[0] <= now or not now.date() <= interval[0].date() < resume_on:
                continue
            if not event.get("id"):
                raise PauseRejected("Не удалось проверить список записей.")
            target = {"id": event["id"], "etag": event.get("etag"),
                      "start": _iso(interval[0]), "end": _iso(interval[1])}
            if _automatic(event, chat_id, rule):
                if not target["etag"]:
                    raise PauseRejected("У автоматической записи нет версии. Обновите список.")
                targets.append({**target, "status": "pending"})
            else:
                preserved.append({**target, "status": "preserved"})
        if len(targets) + len(preserved) > MAX_TARGETS:
            raise PauseRejected("Слишком много записей для одной паузы. Нужна проверка расписания.")
        with self.db.get_session() as session:
            if self._rule(session, chat_id) != rule:
                raise PauseRejected("Расписание изменилось. Откройте подтверждение заново.")
        result = {
            "chat_id": chat_id, "from_on": now.date().isoformat(), "resume_on": resume_on.isoformat(),
            "rule": rule, "targets": sorted(targets, key=lambda item: (item["start"], item["id"])),
            "preserved": sorted(preserved, key=lambda item: (item["start"], item["id"])),
            "requested": len(targets),
        }
        result["fingerprint"] = _fingerprint(result)
        return result

    async def apply(self, chat_id, preview):
        try:
            resume_on = dt.date.fromisoformat(preview["resume_on"])
            expected = preview["fingerprint"]
        except (KeyError, TypeError, ValueError) as error:
            raise PauseRejected("Подтверждение устарело. Откройте паузу заново.") from error
        fresh = await self.preview(chat_id, resume_on)
        if fresh["fingerprint"] != expected:
            raise PauseRejected("Список записей изменился. Проверьте новое подтверждение.")
        operation = uuid.uuid4().hex
        with self.db.get_session() as session:
            with session.begin():
                if self._rule(session, chat_id) != fresh["rule"]:
                    raise PauseRejected("Расписание изменилось. Откройте подтверждение заново.")
                row = session.get(RecurringPause, chat_id)
                if row is not None and (row.phase == "releasing" or row.resume_on > _now().date().isoformat()):
                    raise PauseRejected("Пауза уже действует.")
                if row is None:
                    row = RecurringPause(chat_id=chat_id)
                    session.add(row)
                row.rule_id, row.rule_day, row.rule_time = fresh["rule"][:3]
                row.from_on, row.resume_on = fresh["from_on"], fresh["resume_on"]
                row.operation, row.phase = operation, "releasing"
                row.payload = json.dumps({"version": 2, "rule": fresh["rule"],
                                          "targets": fresh["targets"], "preserved": fresh["preserved"]})
        return await self.retry(chat_id, operation)

    def _snapshot(self, chat_id, operation):
        with self.db.get_session() as session:
            row = session.get(RecurringPause, chat_id)
            if row is None or row.operation != operation:
                raise PauseRejected("Эта пауза больше не актуальна.")
            try:
                current = self._rule(session, chat_id, allow_pending=True)
                valid = current == _stored_rule(row)
            except PauseRejected:
                valid = False
            return {
                "rule": _stored_rule(row),
                "from_on": row.from_on, "resume_on": row.resume_on,
                "targets": json.loads(row.payload)["targets"],
                "valid": valid and row.from_on <= _now().date().isoformat() < row.resume_on,
                "deferred": has_pending_booking_operation(session, chat_id),
            }

    def _save(self, chat_id, operation, event_id=None, status=None, *, network=False):
        with self.db.get_session() as session:
            with session.begin():
                row = session.get(RecurringPause, chat_id)
                if row is None or row.operation != operation:
                    raise PauseRejected("Эта пауза больше не актуальна.")
                payload = json.loads(row.payload)
                for target in payload["targets"]:
                    if target["id"] == event_id and target["status"] == "pending":
                        if network:
                            attempts = target.get("attempts", 0) + 1
                            target["attempts"] = attempts
                            target["due_at"] = int(_now().timestamp()) + min(3600, 30 * 2 ** (attempts - 1))
                            target["status"] = "review" if attempts >= MAX_ATTEMPTS else "pending"
                        else:
                            target["status"] = status
                            if status == "cancelled":
                                from . import meeting_history
                                meeting_history.finish(
                                    self.db, self._history_operation(operation, event_id), session=session,
                                )
                states = {item["status"] for item in payload["targets"]}
                row.phase = "releasing" if "pending" in states else "review" if "review" in states else "active"
                row.payload = json.dumps(payload)
                result = self._result(row)
                notifications = getattr(self.booking_service, "notifications", None)
                if notifications is not None and row.phase != "releasing" and session.get(Client, chat_id):
                    text = (f"Пауза регулярного расписания сохранена: {row.from_on} — до {row.resume_on}. "
                            f"Возобновление с {row.resume_on}. Освобождено: {result['cancelled']}; "
                            f"уже отсутствуют: {result['already_absent']}; нужна проверка: {result['review_count']}. "
                            "Ручные записи и индивидуальные переносы сохранены.")
                    for recipient in {chat_id, settings.NOTIFY_USER_ID} - {None, 0}:
                        notifications.enqueue(f"recurring-pause:{operation}:{row.phase}:{recipient}",
                                              recipient, text, subject_id=chat_id, session=session)
                return result

    @staticmethod
    def _history_operation(operation, event_id):
        return hashlib.sha256(f"pause:{operation}:{event_id}".encode()).hexdigest()

    async def retry(self, chat_id, operation):
        """Recover only the approved versions; no writes after expiry or rule change."""
        snapshot = self._snapshot(chat_id, operation)
        processed = 0
        for target in snapshot["targets"]:
            if target["status"] != "pending":
                continue
            current = self._snapshot(chat_id, operation)
            start = dt.datetime.fromisoformat(target["start"])
            if (not current["valid"] or start <= _now()
                    or not current["from_on"] <= start.astimezone(DEFAULT_TIMEZONE).date().isoformat() < current["resume_on"]):
                self._save(chat_id, operation, target["id"], "review")
                continue
            if current["deferred"]:
                # A legacy/in-flight transfer is temporary, not lost authority.
                # Keep the exact cancellation intent for its next recovery run.
                return self.status(chat_id)
            if target.get("due_at", 0) > _now().timestamp() or processed >= RELEASE_BATCH_SIZE:
                continue
            processed += 1
            try:
                event = await calendar.get_event(target["id"])
                current = self._snapshot(chat_id, operation)
                if not current["valid"] or start <= _now():
                    self._save(chat_id, operation, target["id"], "review")
                    continue
                if current["deferred"]:
                    return self.status(chat_id)
                if event is None:
                    self._save(chat_id, operation, target["id"], "already_absent")
                    continue
                interval = _interval(event)
                same_interval = interval and (_iso(interval[0]), _iso(interval[1])) == (target["start"], target["end"])
                private = _private(event)
                if (same_interval and event.get("summary") == settings.FREE_SLOT_SUMMARY
                        and not private.get("telegram_chat_id")
                        and private.get("meeting_history_operation") == self._history_operation(operation, target["id"])):
                    # The Calendar write succeeded before a lost local commit.
                    # Preserve its cancellation fact without issuing another PUT.
                    self._save(chat_id, operation, target["id"], "cancelled")
                    continue
                if same_interval and (event.get("status") == "cancelled" or (
                        event.get("summary") == settings.FREE_SLOT_SUMMARY and not private.get("telegram_chat_id"))):
                    self._save(chat_id, operation, target["id"], "already_absent")
                    continue
                if (not same_interval or not _automatic(event, chat_id, current["rule"])
                        or event.get("etag") != target["etag"]):
                    self._save(chat_id, operation, target["id"], "review")
                    continue

                def validate_release():
                    latest = self._snapshot(chat_id, operation)
                    if not latest["valid"] or start <= _now():
                        raise calendar.CalendarConflictError("Встреча уже началась или пауза изменилась.")

                from . import meeting_history
                history_operation = self._history_operation(operation, target["id"])
                meeting_history.prepare(
                    self.db, history_operation, chat_id, "cancelled", before=event,
                    actor="client", actor_id=chat_id, reason="Перерыв в регулярных встречах",
                    recurring=True,
                )
                await calendar.update_event(target["id"], {
                    "summary": settings.FREE_SLOT_SUMMARY, "start": event["start"], "end": event["end"],
                    "extendedProperties": {"private": {"meeting_history_operation": history_operation}},
                    **restored_color(event),
                }, target["etag"], before_write=validate_release)
                self._save(chat_id, operation, target["id"], "cancelled")
                from .appointment_history import record_safely
                record_safely(self.db, chat_id, "cancelled", f"{target['id']}:{target['etag']}",
                              event_id=target["id"], old_start=event["start"].get("dateTime"))
            except calendar.CalendarConflictError:
                self._save(chat_id, operation, target["id"], "review")
            except calendar.CalendarServiceError:
                self._save(chat_id, operation, target["id"], network=True)
        return self._save(chat_id, operation)
