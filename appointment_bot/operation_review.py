"""Explicit admin reconciliation: accept a fresh Calendar snapshot, never write it.

The scheduler owns the client/recurring locks. A review is not permission to
replay a Calendar write or discard a journal: its local effects and durable
notices are settled together, only after a second matching preview.
"""

import asyncio
import hashlib
import json
import re

from . import appointment_history, google_calendar_services as calendar
from .admin_booking import AdminBookingService
from .client_card import check_access
from .config import DEFAULT_TIMEZONE, settings
from .database_models import PendingRecurringOperation, PendingReschedule, RecurringBooking, RecurringBookingSkip, RecurringPause
from .recurrence import format_schedule, matches_occurrence, rule_snapshot
from .repositories import DatabaseOperationError
from .rescheduling import _matches, interval, owned, private


class OperationReviewRejected(DatabaseOperationError):
    """Keep the original journal when review authority or its snapshot changed."""


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def review_needed(session, chat_id):
    rows = session.query(PendingReschedule.payload).filter_by(chat_id=chat_id).union_all(
        session.query(PendingRecurringOperation.payload).filter_by(chat_id=chat_id))
    for (payload,) in rows:
        try:
            if json.loads(payload).get("phase") == "review":
                return True
        except (ValueError, TypeError, AttributeError):
            return True  # Offer a safe diagnostic, never silently drop it.
    return False


class OperationReviewService:
    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.db = scheduler.db
        self.booking = scheduler.booking_service

    def _local(self, admin_id, chat_id, expected_client):
        profile = check_access(self.db, admin_id, chat_id, expected_client)
        with self.db.get_session() as session:
            rows = [(model, session.get(model, chat_id)) for model in (PendingReschedule, PendingRecurringOperation)]
            present = [(model, row) for model, row in rows if row is not None]
            if len(present) != 1:
                raise OperationReviewRejected("Операция уже завершена либо журналы противоречат друг другу. Откройте карточку заново.")
            model, row = present[0]
            kind = row.kind if model is PendingRecurringOperation else "reschedule"
            try:
                data = json.loads(row.payload)
                if (data["phase"] != "review" or not re.fullmatch(r"[0-9a-f]{32}", data["operation"])
                        or kind not in {"cancellation", "replacement", "reschedule"}):
                    raise ValueError
                pause = session.get(RecurringPause, chat_id)
                if pause is not None and pause.phase == "releasing":
                    raise OperationReviewRejected("Сначала дождитесь завершения отмен на время перерыва.")
                rule = session.query(RecurringBooking).filter_by(chat_id=chat_id).one_or_none()
                state = {"kind": kind, "payload": row.payload, "profile": profile,
                         "rule": rule_snapshot(rule),
                         "pause": None if pause is None else (pause.operation, pause.phase, pause.payload),
                         "skips": sorted((item.subscription_id, item.target_date) for item in
                                         session.query(RecurringBookingSkip).filter(
                                             RecurringBookingSkip.subscription_id == rule.id).all()) if rule else []}
                schedule = format_schedule(rule) if rule else "Нет регулярного расписания."
            except (ValueError, TypeError, KeyError, AttributeError):
                raise OperationReviewRejected("Журнал повреждён. Автоматическое снятие блокировки запрещено; нужна техническая проверка.") from None
        if kind == "cancellation":
            validated = self.scheduler.recurring_cancellations.pending(chat_id)
        elif kind == "replacement":
            validated = self.scheduler._recurring.replacements.pending(chat_id)
        else:
            validated = self.scheduler.rescheduling.pending(chat_id)
        if validated != data:
            raise OperationReviewRejected("Журнал изменился. Откройте проверку заново.")
        return state, data, schedule

    @staticmethod
    def _targets(kind, data, chat_id):
        try:
            sources = ([item["event"] for item in data["sources"]] if kind == "replacement" else [data["source"]])
            if len(sources) > 128:
                raise ValueError
            for source in sources:
                if (not owned(source, chat_id) or interval(source) is None
                        or not isinstance(source.get("id"), str) or not source["id"]
                        or not isinstance(source.get("etag"), str) or not source["etag"]):
                    raise ValueError
            target = None if kind == "cancellation" else {"id": data["target"]["id"], **data["booking"]}
            if target is not None and (not owned(target, chat_id) or interval(target) is None
                                       or not isinstance(target["id"], str) or not target["id"]):
                raise ValueError
            events = [*sources, *([target] if target is not None else [])]
            if len({event["id"] for event in events}) != len(events):
                raise ValueError
            skip = data.get("skip")
            if skip is not None and (not isinstance(skip, list) or len(skip) != 2
                                     or type(skip[0]) is not int or skip[0] <= 0
                                     or skip[1] != interval(sources[0])[0].date().isoformat()):
                raise ValueError
            if kind != "replacement" and type(data.get("skip_created")) is not bool:
                raise ValueError
            return sources, target
        except (KeyError, ValueError, TypeError, IndexError, AttributeError):
            raise OperationReviewRejected("Не удалось проверить принадлежность и время событий журнала. Блокировка сохранена.") from None

    async def preview(self, admin_id, chat_id, expected_client):
        AdminBookingService.authorize(admin_id, chat_id)
        local, data, schedule = self._local(admin_id, chat_id, expected_client)
        sources, target = self._targets(local["kind"], data, chat_id)
        released = set(data.get("released_ids", [])) if local["kind"] == "replacement" else set()
        events = [*sources, *([target] if target else [])]
        semaphore = asyncio.Semaphore(4)

        async def read(event):
            if event["id"] in released:
                return None  # Already verified releases may belong to another client now.
            async with semaphore:
                value = await calendar.get_event(event["id"])
            if value is not None:
                if (not isinstance(value, dict) or value.get("id") != event["id"]
                        or not isinstance(value.get("etag"), str) or not value["etag"]):
                    raise OperationReviewRejected("Календарь вернул неполные данные. Проверка не завершена.")
                try:
                    owner = private(value).get("telegram_chat_id")
                    if value.get("status") != "cancelled" and (interval(value) is None or
                            (owner == str(chat_id) and not owned(value, chat_id))):
                        raise ValueError
                except (AttributeError, TypeError, ValueError):
                    raise OperationReviewRejected("У события неоднозначная принадлежность или время. Исправьте его в календаре и откройте проверку заново.") from None
            return value

        current = dict(zip((event["id"] for event in events), await asyncio.gather(*(read(event) for event in events))))
        refreshed, _, _ = self._local(admin_id, chat_id, expected_client)
        if refreshed != local:
            raise OperationReviewRejected("Данные изменились во время проверки. Откройте её заново.")
        lines = []
        retained = 0
        for event in events:
            live = current[event["id"]]
            label = "Новое время" if event is target else "Исходная встреча"
            old = interval(event)[0].astimezone(DEFAULT_TIMEZONE).strftime("%d.%m.%Y %H:%M")
            if event["id"] in released:
                result = "ранее освобождена ботом"
            elif owned(live, chat_id):
                retained += 1
                actual = interval(live)[0].astimezone(DEFAULT_TIMEZONE).strftime("%d.%m.%Y %H:%M")
                result = f"сохранится {actual}"
            else:
                result = "записи этого клиента нет"
            lines.append(f"• {label} {old}: {result}.")
        fingerprint = _hash({"local": local, "calendar": current})
        return {"fingerprint": fingerprint, "operation": data["operation"], "kind": local["kind"],
                "schedule": schedule, "lines": lines, "retained": retained,
                "local": local, "data": data, "sources": sources, "target": target, "current": current}

    async def accept(self, admin_id, chat_id, expected_client, expected):
        AdminBookingService.authorize(admin_id, chat_id)
        if (not isinstance(expected, dict) or not isinstance(expected.get("fingerprint"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected["fingerprint"])):
            raise OperationReviewRejected("Подтверждение устарело. Откройте проверку заново.")
        fresh = await self.preview(admin_id, chat_id, expected_client)
        if any(fresh[key] != expected.get(key) for key in ("fingerprint", "operation", "kind")):
            raise OperationReviewRejected("Календарь или данные клиента изменились. Подтвердите новое состояние.")
        data, current = fresh["data"], fresh["current"]
        notifications = getattr(self.booking, "notifications", None)
        if notifications is None:
            raise OperationReviewRejected("Сервис уведомлений недоступен. Журнал сохранён.")
        with self.db.get_session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            current_local, _, _ = self._local(admin_id, chat_id, expected_client)
            if current_local != fresh["local"]:
                raise OperationReviewRejected("Данные изменились. Подтвердите новое состояние.")
            model = PendingReschedule if fresh["kind"] == "reschedule" else PendingRecurringOperation
            row = session.get(model, chat_id)
            if row is None or row.payload != fresh["local"]["payload"]:
                raise OperationReviewRejected("Операция изменилась. Откройте карточку заново.")
            rule = session.query(RecurringBooking).filter_by(chat_id=chat_id).one_or_none()
            if rule_snapshot(rule) != tuple(fresh["local"]["rule"]):
                raise OperationReviewRejected("Регулярное расписание изменилось. Подтвердите проверку заново.")
            target = fresh["target"]
            target_live = current[target["id"]] if target is not None else None
            # The first meeting of an already committed replacement is itself
            # a recurring occurrence. If the admin accepts its absence/move,
            # the next renewal must not recreate that original target date.
            if target is not None and rule is not None:
                target_start = interval(target)[0].astimezone(DEFAULT_TIMEZONE)
                if (not (owned(target_live, chat_id) and interval(target_live) == interval(target))
                        and matches_occurrence(rule, target_start.date(), target_start.strftime("%H:%M"))):
                    key = (rule.id, target_start.date().isoformat())
                    if session.get(RecurringBookingSkip, key) is None:
                        session.add(RecurringBookingSkip(subscription_id=key[0], target_date=key[1]))
            moved_to_target = (fresh["kind"] == "reschedule" and owned(target_live, chat_id)
                               and not owned(current[fresh["sources"][0]["id"]], chat_id))
            for source in fresh["sources"]:
                live = current[source["id"]]
                same = owned(live, chat_id) and interval(live) == interval(source)
                start = interval(source)[0].astimezone(DEFAULT_TIMEZONE)
                key = (rule.id, start.date().isoformat()) if rule else None
                if (rule and matches_occurrence(rule, start.date(), start.strftime("%H:%M"))
                        and private(source).get("recurring_subscription_id") in (None, str(rule.id))):
                    skip = session.get(RecurringBookingSkip, key)
                    if not same and skip is None:
                        session.add(RecurringBookingSkip(subscription_id=key[0], target_date=key[1]))
                    elif same and skip is not None and data.get("skip_created") and data.get("skip") == list(key):
                        session.delete(skip)
                if not same and not moved_to_target:
                    moved = owned(live, chat_id)
                    appointment_history.record(session, chat_id, "rescheduled" if moved else "cancelled",
                        f"review:{data['operation']}:{source['id']}" if moved else f"{source['id']}:{source['etag']}",
                        event_id=source["id"], old_start=start.isoformat(),
                        new_start=interval(live)[0].isoformat() if moved else None)
            if moved_to_target:
                appointment_history.record(session, chat_id, "rescheduled", data["operation"], event_id=target["id"],
                    old_start=interval(fresh["sources"][0])[0].isoformat(), new_start=interval(target_live)[0].isoformat())
            elif target is not None and owned(target_live, chat_id):
                identity = f"{target['id']}:{data['target']['etag']}"
                from .first_booking import enqueue_confirmed_booking
                enqueue_confirmed_booking(self.db, notifications, chat_id,
                    f"operation-review:{data['operation']}:booking", "✅ После проверки подтверждена встреча клиента "
                    f"ID {chat_id} на {interval(target_live)[0].astimezone(DEFAULT_TIMEZONE):%d.%m.%Y %H:%M}.",
                    settings.NOTIFY_USER_ID, history_identity=identity, session=session)
                appointment_history.record(session, chat_id, "booked", identity,
                                           event_id=target["id"], new_start=interval(target_live)[0].isoformat())
            # Explicit review accepts the existing rule and events; it neither
            # claims that the initial operation succeeded nor silently rolls back.
            body = ("✅ Терапевт проверил изменение записи.\n\n"
                    "Фактические встречи в календаре сохранены. Блокировка действий снята.\n"
                    f"Регулярное расписание: {fresh['schedule']}\n\n"
                    "Проверьте актуальные встречи в разделе «Мои записи».")
            notifications.enqueue(f"operation-review:{data['operation']}:client", chat_id, body,
                                  subject_id=chat_id, session=session)
            reason = (f"\nПричина исходного запроса отмены: {data['reason']}"
                      if fresh["kind"] == "cancellation" and data.get("reason") else "")
            notifications.enqueue(f"operation-review:{data['operation']}:admin", admin_id,
                f"✅ Проверка клиента ID {chat_id} завершена. Календарь не изменён; текущее правило сохранено. "
                "Пропуски исходных дат согласованы с подтверждённым состоянием." + reason,
                subject_id=chat_id, session=session)
            self._settle_history(chat_id, fresh, session)
            session.delete(row)
            session.commit()
        self.booking._invalidate_appointment_batches(chat_id)
        return {"message": "✅ Проверка завершена. Календарь и текущее регулярное правило сохранены. Клиент получит уведомление.",
                "operation": data["operation"]}

    def _settle_history(self, chat_id, fresh, session):
        """Accept only protocol evidence, never infer a cancellation from absence.

        Administrative reconciliation accepts today's Calendar state, not the
        original operation's success. Keep uncertain old meetings visible when
        a human edited/reused an event; no invented actor or reason is recorded.
        """
        from . import meeting_history
        from .database_models import MeetingHistoryChange

        def abort_pending(operation):
            change = session.get(MeetingHistoryChange, operation)
            if change is not None and change.phase == "pending":
                meeting_history.abort(self.db, operation, session=session)

        data, current, kind = fresh["data"], fresh["current"], fresh["kind"]
        if kind == "reschedule":
            from .rescheduling import RescheduleService
            operation = RescheduleService(self.db)._prepare_history(chat_id, data, session)
            source, target = current[data["source"]["id"]], current[data["target"]["id"]]
            if _matches(source, data["released"]) and _matches(target, data["booking"]):
                meeting_history.finish(self.db, operation, session=session)
            else:
                abort_pending(operation)
                if not (owned(source, chat_id) and interval(source) == interval(data["source"])):
                    meeting_history.mark_uncertain(self.db, chat_id, data["source"], session=session)
        elif kind == "cancellation":
            from .recurring_cancellation import RecurringCancellationService
            operation = RecurringCancellationService(self.db, self.booking)._prepare_history(chat_id, data, session)
            change = session.get(MeetingHistoryChange, operation)
            if change is not None and change.phase == "applied":
                return  # A later reuse cannot undo a proven cancellation.
            source = current[data["source"]["id"]]
            if _matches(source, data["released"]):
                meeting_history.finish(self.db, operation, session=session)
            else:
                abort_pending(operation)
                if not (owned(source, chat_id) and interval(source) == interval(data["source"])):
                    meeting_history.mark_uncertain(self.db, chat_id, data["source"], session=session)
        else:
            from .recurring_replacement import RecurringRuleReplacementService
            operation = RecurringRuleReplacementService(self.db, self.booking)._prepare_history(chat_id, data, session)
            target = current[data["target"]["id"]]
            if _matches(target, data["booking"]):
                meeting_history.finish(self.db, operation, session=session)
            else:
                change = session.get(MeetingHistoryChange, operation)
                if change is not None and change.phase == "applied":
                    meeting_history.mark_uncertain(
                        self.db, chat_id, {**data["booking"], "id": data["target"]["id"]}, session=session,
                    )
                else:
                    abort_pending(operation)
            for source in data["sources"]:
                event = source["event"]
                operation = RecurringRuleReplacementService._source_history_operation(data, event["id"])
                change = session.get(MeetingHistoryChange, operation)
                if change is not None and change.phase == "applied":
                    continue
                if event["id"] in data["released_ids"]:
                    # This confirmed cancellation may since have been rebooked
                    # by somebody else. Its fact is independent of that reuse.
                    meeting_history.finish(self.db, operation, session=session)
                    continue
                live = current[event["id"]]
                if _matches(live, source["released"]):
                    meeting_history.finish(self.db, operation, session=session)
                else:
                    abort_pending(operation)
                    if not (owned(live, chat_id) and interval(live) == interval(event)):
                        meeting_history.mark_uncertain(self.db, chat_id, event, session=session)
