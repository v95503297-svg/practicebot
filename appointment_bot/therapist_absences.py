"""Persistent date exclusions, never cancellation of already created meetings."""

import asyncio
import datetime as dt
import hashlib
import json
import time

from sqlalchemy.exc import SQLAlchemyError

from .calendar_event_types import event_interval
from .config import DEFAULT_TIMEZONE, settings
from .database_models import TherapistAbsence
from .google_calendar_client import CalendarConflictError


MAX_ABSENCE_DAYS = 366


class TherapistAbsenceRejected(ValueError):
    """Safe rejection of an invalid/stale administrator operation."""


class TherapistUnavailableError(CalendarConflictError):
    """The selected interval overlaps the therapist's unavailable dates."""


def _authorize(admin_id):
    if type(admin_id) is not int or admin_id not in settings.ADMIN_IDS:
        raise TherapistAbsenceRejected("Эта операция доступна только администратору.")


def _date(value):
    try:
        result = dt.date.fromisoformat(value)
        if result.isoformat() != value:
            raise ValueError
        return result
    except (ValueError, TypeError):
        raise TherapistAbsenceRejected("Укажите дату в формате ГГГГ-ММ-ДД.") from None


def _range(from_on, through_on, *, validate_future=False):
    first, last = _date(from_on), _date(through_on)
    if (last >= dt.date.max or last < first or (last - first).days >= MAX_ABSENCE_DAYS
            or (validate_future and first < dt.datetime.now(DEFAULT_TIMEZONE).date())):
        raise TherapistAbsenceRejected("Выберите даты начиная с сегодняшнего дня; период — не более 366 дней.")
    return first, last


def _row(row):
    return {name: getattr(row, name) for name in ("id", "from_on", "through_on", "created_by", "created_at")}


def _rows(session):
    return [_row(row) for row in session.query(TherapistAbsence).order_by(TherapistAbsence.id).all()]


def _fingerprint(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def unavailable_intervals(session):
    """Detached half-open local intervals, rejecting corrupt stored dates."""
    result = []
    try:
        for row in session.query(TherapistAbsence).all():
            first, last = _range(row.from_on, row.through_on)
            begin = DEFAULT_TIMEZONE.localize(dt.datetime.combine(first, dt.time.min))
            end = DEFAULT_TIMEZONE.localize(dt.datetime.combine(last + dt.timedelta(days=1), dt.time.min))
            result.append((begin, end))
    except (SQLAlchemyError, ValueError, OverflowError):
        raise TherapistUnavailableError("Не удалось проверить нерабочие даты терапевта. Попробуйте позже.") from None
    return result


def overlaps(interval, unavailable):
    return any(first < interval[1] and interval[0] < last for first, last in unavailable)


class TherapistAbsenceService:
    def __init__(self, db):
        self.db = db
        # Database is an injected application instance, not global state. Every
        # availability consumer sharing it must serialize save/remove with PUT.
        if not hasattr(db, "_therapist_availability_lock"):
            db._therapist_availability_lock = asyncio.Lock()
        self.operation_lock = db._therapist_availability_lock

    def list_absences(self, admin_id):
        _authorize(admin_id)
        try:
            with self.db.get_session() as session:
                return _rows(session)
        except SQLAlchemyError:
            raise TherapistAbsenceRejected("Не удалось прочитать нерабочие даты.") from None

    def preview(self, admin_id, from_on, through_on):
        _authorize(admin_id)
        _range(from_on, through_on, validate_future=True)
        rows = self.list_absences(admin_id)
        if any(row["from_on"] <= through_on and from_on <= row["through_on"] for row in rows):
            raise TherapistAbsenceRejected("Этот период пересекается с уже сохранёнными нерабочими датами.")
        return {"from_on": from_on, "through_on": through_on, "fingerprint": _fingerprint(rows)}

    async def save(self, admin_id, preview):
        _authorize(admin_id)
        if not isinstance(preview, dict):
            raise TherapistAbsenceRejected("Подтверждение устарело. Выберите даты заново.")
        _range(preview.get("from_on"), preview.get("through_on"), validate_future=True)
        async with self.operation_lock:
            try:
                with self.db.get_session() as session:
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                    rows = _rows(session)
                    if (_fingerprint(rows) != preview.get("fingerprint")
                            or any(row["from_on"] <= preview["through_on"] and preview["from_on"] <= row["through_on"] for row in rows)):
                        raise TherapistAbsenceRejected("Нерабочие даты изменились. Подтвердите актуальный период.")
                    row = TherapistAbsence(from_on=preview["from_on"], through_on=preview["through_on"],
                                           created_by=admin_id, created_at=int(time.time()))
                    session.add(row)
                    session.flush()
                    result = _row(row)
                    session.commit()
                    return result
            except SQLAlchemyError:
                raise TherapistAbsenceRejected("Не удалось сохранить нерабочие даты.") from None

    def preview_remove(self, admin_id, absence_id):
        _authorize(admin_id)
        if type(absence_id) is not int or absence_id <= 0:
            raise TherapistAbsenceRejected("Выберите сохранённый период.")
        rows = self.list_absences(admin_id)
        row = next((row for row in rows if row["id"] == absence_id), None)
        if row is None:
            raise TherapistAbsenceRejected("Период уже удалён. Обновите список.")
        return {"absence": row, "fingerprint": _fingerprint(rows)}

    async def remove(self, admin_id, preview):
        _authorize(admin_id)
        if not isinstance(preview, dict) or not isinstance(preview.get("absence"), dict):
            raise TherapistAbsenceRejected("Подтверждение устарело. Выберите период заново.")
        async with self.operation_lock:
            try:
                with self.db.get_session() as session:
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                    rows = _rows(session)
                    if _fingerprint(rows) != preview.get("fingerprint") or preview["absence"] not in rows:
                        raise TherapistAbsenceRejected("Нерабочие даты изменились. Подтвердите удаление заново.")
                    session.delete(session.get(TherapistAbsence, preview["absence"]["id"]))
                    session.commit()
                    return True
            except SQLAlchemyError:
                raise TherapistAbsenceRejected("Не удалось удалить период.") from None

    def intervals(self):
        try:
            with self.db.get_session() as session:
                return unavailable_intervals(session)
        except SQLAlchemyError:
            raise TherapistUnavailableError("Не удалось проверить нерабочие даты терапевта. Попробуйте позже.") from None

    def ensure_available(self, start_obj, end_obj):
        interval = event_interval(start_obj, end_obj)
        if interval is None or overlaps(interval, self.intervals()):
            raise TherapistUnavailableError("В это время терапевт не работает. Выберите другое время.")

    def filter_day_slots(self, slots):
        periods = self.intervals()
        return [slot for slot in slots if (interval := event_interval(slot.get("start_obj"), slot.get("end_obj")))
                and not overlaps(interval, periods)]

    def filter_slots(self, slots_by_date):
        periods = self.intervals()
        result = {}
        for day, slots in slots_by_date.items():
            allowed = [slot for slot in slots if (interval := event_interval(slot.get("start_obj"), slot.get("end_obj")))
                       and not overlaps(interval, periods)]
            if allowed:
                result[day] = allowed
        return result
