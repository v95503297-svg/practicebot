"""Recoverable cancellation of one occurrence, including its durable skip.

The caller owns the client's operation lock. Intent and skip are committed
before Calendar is freed; outcome, history and outbox are committed together.
"""

import datetime as dt
import json
import logging
import uuid
from copy import deepcopy

from sqlalchemy.exc import SQLAlchemyError

from . import appointment_history, google_calendar_services as calendar
from .config import DEFAULT_TIMEZONE, settings
from .database_models import Client, BlockedUser, PendingRecurringOperation, PendingReschedule, RecurringBooking, RecurringBookingSkip
from .recurrence import matches_occurrence
from .repositories import DatabaseOperationError, ensure_pause_settled, ensure_recurring_operation_settled
from .rescheduling import _fingerprint, _matches, interval, private
from .services import CancellationResult, _future_cancellation_interval, normalize_cancellation_reason

logger = logging.getLogger(__name__)


class RecurringCancellationPending(calendar.CalendarServiceError):
    """The persisted intent is recoverable; do not repeat the cancellation."""


class RecurringCancellationService:
    def __init__(self, db, booking_service):
        self.db, self.booking_service = db, booking_service

    def pending_ids(self):
        with self.db.get_session() as session:
            return [row[0] for row in session.query(PendingRecurringOperation.chat_id).filter_by(kind="cancellation").all()]

    def pending(self, chat_id):
        with self.db.get_session() as session:
            row = session.get(PendingRecurringOperation, chat_id)
            if row is None or row.kind != "cancellation":
                return None
            try:
                data = json.loads(row.payload)
                source, released, skip, client = data["source"], data["released"], data["skip"], data["client"]
                if (type(data["version"]) is not int or data["version"] != 1
                        or type(data["chat_id"]) is not int or data["chat_id"] != chat_id
                        or data["phase"] not in {"intent", "release", "review"}
                        or not isinstance(data["operation"], str) or len(data["operation"]) != 32
                        or not isinstance(source.get("id"), str) or not source["id"]
                        or not isinstance(source.get("etag"), str) or not source["etag"]
                        or private(source).get("telegram_chat_id") != str(chat_id)
                        or source.get("status") == "cancelled"
                        or interval(source) is None or interval(source) != interval(released)
                        or released.get("summary") != settings.FREE_SLOT_SUMMARY
                        or private(released) != {"recurring_cancel_id": data["operation"]}
                        or data["fingerprint"] != _fingerprint(source)
                        or type(data["skip_created"]) is not bool
                        or not isinstance(skip, list) or len(skip) != 2
                        or type(skip[0]) is not int or skip[0] <= 0
                        or skip[1] != interval(source)[0].date().isoformat()
                        or (data["subscription_id"] is not None and
                            (type(data["subscription_id"]) is not int or data["subscription_id"] != skip[0]))
                        or (data["admin"] is not None and
                            (type(data["admin"]) is not int or data["admin"] <= 0))
                        or normalize_cancellation_reason(data["reason"]) != data["reason"]
                        or not isinstance(client, dict)
                        or set(client) != {"chat_id", "name", "telegram_contact", "reminder_hours"}
                        or type(client["chat_id"]) is not int or client["chat_id"] != chat_id
                        or not isinstance(client["name"], str)
                        or (client["telegram_contact"] is not None and not isinstance(client["telegram_contact"], str))
                        or (client["reminder_hours"] is not None and type(client["reminder_hours"]) not in (int, float))
                        or data["reserved_intervals"] != [{"start": source["start"], "end": source["end"]}]):
                    raise ValueError("Invalid cancellation journal")
                rule = session.get(RecurringBooking, skip[0])
                if rule is None or rule.chat_id != chat_id:
                    raise ValueError("Cancellation rule owner changed")
                return data
            except (KeyError, ValueError, TypeError, AttributeError, IndexError):
                raise DatabaseOperationError("Журнал отмены требует проверки. Автоматические изменения остановлены.") from None

    async def start_if_recurring(self, chat_id, source, free_body, subscription_id, *,
                                 cancellation_reason=None, cancelled_by_admin=None):
        cancellation_reason = normalize_cancellation_reason(cancellation_reason)
        start, _ = _future_cancellation_interval(source)
        if (not isinstance(source.get("id"), str) or not source["id"]
                or not isinstance(source.get("etag"), str) or not source["etag"]
                or private(source).get("telegram_chat_id") != str(chat_id)
                or interval(free_body) != interval(source)
                or free_body.get("summary") != settings.FREE_SLOT_SUMMARY
                or (cancelled_by_admin is not None and
                    (type(cancelled_by_admin) is not int or cancelled_by_admin not in settings.ADMIN_IDS))):
            raise DatabaseOperationError("Не удалось проверить данные отменяемой встречи.")
        date, time = start.date().isoformat(), start.strftime("%H:%M")
        with self.db.get_session() as session:
            ensure_pause_settled(session, chat_id)
            if session.get(PendingReschedule, chat_id) is not None:
                raise DatabaseOperationError("Сначала дождитесь завершения переноса встречи.")
            rule = session.query(RecurringBooking).filter_by(chat_id=chat_id).first()
            if (rule is None or (subscription_id is not None and rule.id != subscription_id)
                    or not matches_occurrence(rule, start.date(), time)):
                return None
            client = session.get(Client, chat_id)
            if client is None or session.get(BlockedUser, chat_id) is not None:
                raise DatabaseOperationError("Профиль клиента изменился. Откройте запись заново.")
            operation = uuid.uuid4().hex
            released = deepcopy(free_body)
            released["extendedProperties"] = {"private": {"recurring_cancel_id": operation}}
            skip_key = (rule.id, date)
            skip_created = session.get(RecurringBookingSkip, skip_key) is None
            if skip_created:
                session.add(RecurringBookingSkip(subscription_id=rule.id, target_date=date))
            data = dict(version=1, chat_id=chat_id, operation=operation, phase="intent",
                        source=deepcopy(source), fingerprint=_fingerprint(source), released=released,
                        skip=list(skip_key), skip_created=skip_created,
                        subscription_id=subscription_id, reason=cancellation_reason, admin=cancelled_by_admin,
                        client={name: getattr(client, name) for name in ("chat_id", "name", "telegram_contact", "reminder_hours")},
                        reserved_intervals=[{"start": source["start"], "end": source["end"]}])
            self._prepare_history(chat_id, data, session)
            session.add(PendingRecurringOperation(chat_id=chat_id, kind="cancellation", payload=json.dumps(data, ensure_ascii=False)))
            session.commit()
        result = await self.resume(chat_id)
        if not result:
            raise calendar.CalendarConflictError(
                "Запись изменилась. Бот не отменял текущую встречу; проверьте «Мои записи»."
            )
        return result

    def _prepare_history(self, chat_id, data, session):
        from . import meeting_history
        return meeting_history.prepare(
            self.db, f"recurring-cancel:{data['operation']}", chat_id, "cancelled",
            before=data["source"], actor="therapist" if data["admin"] is not None else "client",
            actor_id=data["admin"] if data["admin"] is not None else chat_id,
            reason=data["reason"], recurring=True, session=session,
        )

    def _save(self, session, chat_id, data):
        row = session.get(PendingRecurringOperation, chat_id)
        if row is None or row.kind != "cancellation":
            raise DatabaseOperationError("Журнал отмены изменился.")
        ensure_recurring_operation_settled(session, chat_id, operation=data["operation"])
        row.payload = json.dumps(data, ensure_ascii=False)
        return row

    def _allowed(self, chat_id, data):
        with self.db.get_session() as session:
            ensure_pause_settled(session, chat_id, operation=data["operation"])
            row = session.get(PendingRecurringOperation, chat_id)
            client = session.get(Client, chat_id)
            rule = session.get(RecurringBooking, data["skip"][0])
            if (row is None or row.kind != "cancellation"
                    or client is None or session.get(BlockedUser, chat_id) is not None
                    or rule is None or rule.chat_id != chat_id
                    or not matches_occurrence(rule, interval(data["source"])[0].date(), interval(data["source"])[0].strftime("%H:%M"))):
                return False
            if data["admin"] is not None:
                return (type(data["admin"]) is int and data["admin"] in settings.ADMIN_IDS
                        and {name: getattr(client, name) for name in data["client"]} == data["client"])
            return True

    def _finish(self, chat_id, data, cancelled):
        source = data["source"]
        start = interval(source)[0]
        date, time = start.date().isoformat(), start.strftime("%H:%M")
        admin_key = client_key = None
        with self.db.get_session() as session:
            row = self._save(session, chat_id, data)
            from . import meeting_history
            history_operation = self._prepare_history(chat_id, data, session)
            if cancelled:
                meeting_history.finish(self.db, history_operation, session=session)
            else:
                meeting_history.abort(self.db, history_operation, session=session)
            if cancelled:
                # Reassert the skip in the same transaction that forgets the intent.
                if session.get(RecurringBookingSkip, tuple(data["skip"])) is None:
                    session.add(RecurringBookingSkip(subscription_id=data["skip"][0], target_date=date))
                appointment_history.record(session, chat_id, "cancelled", f"{source['id']}:{source['etag']}",
                                           event_id=source["id"], old_start=start.isoformat())
                admin_key = self.booking_service._enqueue_cancellation_notification(
                    chat_id, source, date, time, cancellation_reason=data["reason"],
                    cancelled_by_admin=data["admin"], session=session)
                client_key = self.booking_service._enqueue_client_cancellation_notification(
                    chat_id, source, date, time, cancelled_by_admin=data["admin"], session=session)
            elif data["skip_created"]:
                skip = session.get(RecurringBookingSkip, tuple(data["skip"]))
                if skip is not None:
                    session.delete(skip)
            if not cancelled:
                self.booking_service._enqueue_notification(
                    "recurring_cancel_unchanged", f"recurring-cancel:{data['operation']}:unchanged:client", chat_id,
                    "Отмену встречи не удалось подтвердить: событие или профиль изменились. "
                    "Бот не стал изменять текущую встречу. Проверьте раздел «Мои записи» или свяжитесь с терапевтом.",
                    recipient_id=chat_id, session=session)
            session.delete(row)
            session.commit()
        self.booking_service._invalidate_appointment_batches(chat_id)
        return CancellationResult(cancelled, date, time, data["subscription_id"], admin_key, client_key, True)

    def _review(self, chat_id, data):
        data["phase"] = "review"
        with self.db.get_session() as session:
            self._save(session, chat_id, data)
            self.booking_service._enqueue_notification(
                "recurring_cancel_review", f"recurring-cancel:{data['operation']}:review", chat_id,
                f"⚠️ Отмена регулярной встречи клиента ID {chat_id} требует проверки: событие изменилось в календаре. "
                "Автоматическое восстановление этой даты остановлено.", session=session)
            self.booking_service._enqueue_notification(
                "recurring_cancel_review", f"recurring-cancel:{data['operation']}:review:client", chat_id,
                "Отмена встречи требует проверки терапевтом: событие изменилось в календаре. "
                "Повторять действие не нужно — информация сохранена, бот уведомит терапевта.",
                recipient_id=chat_id, session=session)
            session.commit()
        raise RecurringCancellationPending("Отмена требует проверки терапевтом. Повторять действие не нужно.")

    async def resume(self, chat_id):
        data = self.pending(chat_id)
        if data is None:
            return None
        if data["phase"] == "review":
            raise RecurringCancellationPending("Отмена требует проверки терапевтом. Повторять действие не нужно.")
        with self.db.get_session() as session:
            ensure_pause_settled(session, chat_id, operation=data["operation"])
        try:
            event = await calendar.get_event(data["source"]["id"])
            if event and _matches(event, data["released"]) and not private(event).get("telegram_chat_id"):
                return self._finish(chat_id, data, True)
            unchanged = event and _fingerprint(event) == data["fingerprint"]
            if not unchanged:
                if data["phase"] == "intent":
                    # No PUT has been attempted in this phase; only undo our skip.
                    return self._finish(chat_id, data, False)
                return self._review(chat_id, data)
            if not self._allowed(chat_id, data) or interval(event)[0] <= dt.datetime.now(DEFAULT_TIMEZONE):
                return self._finish(chat_id, data, False)
            data["phase"] = "release"
            with self.db.get_session() as session:
                self._save(session, chat_id, data)
                session.commit()

            def validate():
                _future_cancellation_interval(event)
                if not self._allowed(chat_id, data):
                    raise calendar.CalendarConflictError("Профиль или регулярное правило изменились.")

            await calendar.update_event(event["id"], data["released"], expected_etag=event["etag"], before_write=validate)
            self.booking_service._invalidate_appointment_batches(chat_id)
            verified = await calendar.get_event(event["id"])
            if not verified or not _matches(verified, data["released"]) or private(verified).get("telegram_chat_id"):
                return self._review(chat_id, data)
            return self._finish(chat_id, data, True)
        except RecurringCancellationPending:
            raise
        except (calendar.CalendarServiceError, SQLAlchemyError):
            logger.warning("Recurring cancellation pending: operation=%s", data["operation"])
            raise RecurringCancellationPending("Отмена ещё проверяется. Бот завершит её автоматически; повторять действие не нужно.") from None
