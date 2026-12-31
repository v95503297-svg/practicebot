"""Opt-in Moscow calendar digests with durable period dedupe and outbox delivery.

Preferences belong to an administrator, not to a client profile. Saving settings
never sends a report. The scheduler catches up at most six hours, not a backlog;
changing settings invalidates pending messages but never replays a used period.
"""

import asyncio
import calendar
import datetime as dt
import logging
import re
import time
import uuid
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from .config import DEFAULT_TIMEZONE, settings
from .database_models import NotificationOutbox, TherapistDigestPreference
from .repositories import DatabaseOperationError

logger = logging.getLogger(__name__)
KINDS = ("day", "week_plan", "week_result", "month_result")
DEFAULTS = {"day": (540, 0, 0), "week_plan": (1080, 6, 0),
            "week_result": (1260, 6, 0), "month_result": (1260, 0, 0)}
GRACE_SECONDS = 6 * 3600
MAX_PARTS = 12
KEY_PATTERN = re.compile(
    r"^therapist_digest:([1-9][0-9]{0,18}):(day|week_plan|week_result|month_result):"
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}):([0-9a-f]{32}):([0-9]{1,2})$"
)


@dataclass(frozen=True)
class Preference:
    kind: str
    enabled: bool
    minute: int
    weekday: int
    month_day: int
    version: str | None
    last_period: str | None = None
    activated_at: int = 0
    last_expires_at: int | None = None


def authorize(admin_id):
    if type(admin_id) is not int or admin_id <= 0 or admin_id not in settings.ADMIN_IDS:
        raise ValueError("Настройки доступны только терапевту в личном чате.")


def local_time(now):
    if not isinstance(now, dt.datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Требуется время с часовым поясом.")
    return now.astimezone(DEFAULT_TIMEZONE)


def midnight(day):
    return DEFAULT_TIMEZONE.localize(dt.datetime.combine(day, dt.time()))


def at_minute(day, minute):
    return DEFAULT_TIMEZONE.localize(dt.datetime.combine(day, dt.time(*divmod(minute, 60))))


def month_start(day, shift=0):
    number = day.year * 12 + day.month - 1 + shift
    year, month = divmod(number, 12)
    return dt.date(year, month + 1, 1)


def monthly_date(day, mode):
    return day.replace(day=calendar.monthrange(day.year, day.month)[1] if mode == 0 else 1)


def recent_due(pref: Preference, now: dt.datetime) -> dt.datetime:
    """Most recent configured wall-clock occurrence, including one before midnight."""
    now = local_time(now)
    day = now.date()
    if pref.kind == "day":
        candidate = at_minute(day, pref.minute)
        return candidate if candidate <= now else at_minute(day - dt.timedelta(days=1), pref.minute)
    if pref.kind in ("week_plan", "week_result"):
        day -= dt.timedelta(days=(day.weekday() - pref.weekday) % 7)
        candidate = at_minute(day, pref.minute)
        return candidate if candidate <= now else at_minute(day - dt.timedelta(days=7), pref.minute)
    if pref.kind == "month_result":
        candidate = at_minute(monthly_date(day, pref.month_day), pref.minute)
        return candidate if candidate <= now else at_minute(
            monthly_date(month_start(day, -1), pref.month_day), pref.minute,
        )
    raise ValueError("Неизвестный обзор.")


def next_due(pref: Preference, now: dt.datetime) -> dt.datetime:
    now = local_time(now)
    recent = recent_due(pref, now)
    if recent >= now:
        return recent
    if pref.kind == "month_result":
        return at_minute(monthly_date(month_start(recent.date(), 1), pref.month_day), pref.minute)
    return at_minute(recent.date() + dt.timedelta(days=1 if pref.kind == "day" else 7), pref.minute)


def report_period(pref: Preference, due: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    day = local_time(due).date()
    if pref.kind == "day":
        first, end = day, day + dt.timedelta(days=1)
    elif pref.kind in ("week_plan", "week_result"):
        monday = day - dt.timedelta(days=day.weekday())
        if pref.kind == "week_plan":
            first = monday if day.weekday() == 0 else monday + dt.timedelta(days=7)
        else:
            first = monday - dt.timedelta(days=7) if day.weekday() == 0 else monday
        end = first + dt.timedelta(days=7)
    elif pref.kind == "month_result":
        first = month_start(day, -1 if pref.month_day == 1 else 0)
        end = month_start(first, 1)
    else:
        raise ValueError("Неизвестный обзор.")
    return midnight(first), midnight(end)


def deadline(pref, due):
    expires = due + dt.timedelta(seconds=GRACE_SECONDS)
    return min(expires, midnight(due.date() + dt.timedelta(days=1))) if pref.kind == "day" else expires


def _snapshot(row, kind):
    if row is None:
        minute, weekday, month_day = DEFAULTS[kind]
        return Preference(kind, False, minute, weekday, month_day, None)
    return Preference(row.kind, bool(row.enabled), row.minute, row.weekday, row.month_day,
                      row.version, row.last_period, row.activated_at, row.last_expires_at)


class TherapistDigestService:
    def __init__(self, db, notifications, *, clock=time.time, renderer=None):
        self.db, self.notifications, self.clock = db, notifications, clock
        self.renderer = renderer
        self._running = asyncio.Lock()
        self.notifications.register_validator("therapist_digest", self.validate_delivery)

    def _now(self):
        return dt.datetime.fromtimestamp(self.clock(), DEFAULT_TIMEZONE)

    def list_preferences(self, admin_id):
        authorize(admin_id)
        try:
            with self.db.get_session() as session:
                rows = {row.kind: row for row in session.scalars(select(TherapistDigestPreference).where(
                    TherapistDigestPreference.admin_id == admin_id,
                ))}
                return [_snapshot(rows.get(kind), kind) for kind in KINDS]
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось прочитать настройки обзоров.") from None

    def get_preference(self, admin_id, kind):
        if kind not in KINDS:
            raise ValueError("Неизвестный обзор.")
        return next(item for item in self.list_preferences(admin_id) if item.kind == kind)

    def update_preference(self, admin_id, kind, *, enabled, minute, weekday, month_day, expected_version):
        authorize(admin_id)
        if (kind not in KINDS or type(enabled) is not bool
                or type(minute) is not int or not 0 <= minute < 1440
                or type(weekday) is not int or not 0 <= weekday < 7
                or type(month_day) is not int or month_day not in (0, 1)):
            raise ValueError("Проверьте день и время отправки.")
        try:
            with self.db.get_session() as session:
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                row = session.get(TherapistDigestPreference, (admin_id, kind))
                current = _snapshot(row, kind)
                if current.version != expected_version:
                    raise ValueError("Настройки уже изменились. Откройте обзор заново.")
                if row is not None and (current.enabled, current.minute, current.weekday, current.month_day) == (
                        enabled, minute, weekday, month_day):
                    return current
                if row is None:
                    row = TherapistDigestPreference(admin_id=admin_id, kind=kind)
                    session.add(row)
                row.enabled, row.minute, row.weekday, row.month_day = int(enabled), minute, weekday, month_day
                row.version, row.activated_at = uuid.uuid4().hex, int(self.clock())
                # Keep last_period across edits: no second auto-report for a used period.
                prefix = f"therapist_digest:{admin_id}:{kind}:"
                session.execute(update(NotificationOutbox).where(
                    NotificationOutbox.kind == "therapist_digest", NotificationOutbox.recipient_id == admin_id,
                    NotificationOutbox.key.startswith(prefix), NotificationOutbox.status.in_(("pending", "sending")),
                ).values(status="suppressed", text="", markup_json=None, lease_token=None,
                         lease_until=None, updated_at=int(self.clock()), error_category="settings_changed"))
                session.flush()
                result = _snapshot(row, kind)
                session.commit()
                return result
        except SQLAlchemyError:
            raise DatabaseOperationError("Не удалось сохранить настройки обзоров.") from None

    async def _render(self, kind, start, end, now):
        renderer = self.renderer
        if renderer is None:
            from .therapist_digest_reports import render_digest
            messages = await render_digest(kind, start, end, now, db=self.db)
        else:
            messages = await renderer(kind, start, end, now)
        if (not isinstance(messages, list) or not 1 <= len(messages) <= MAX_PARTS
                or any(not isinstance(text, str) or not text or len(text.encode("utf-16-le")) // 2 > 3500
                       for text in messages)):
            raise ValueError("Некорректный обзор.")
        return messages

    async def preview(self, admin_id, kind):
        pref = self.get_preference(admin_id, kind)
        now = self._now()
        start, end = report_period(pref, next_due(pref, now))
        messages = await self._render(kind, start, end, now)
        authorize(admin_id)
        return messages

    def _pending(self, now):
        result = []
        with self.db.get_session() as session:
            rows = session.scalars(select(TherapistDigestPreference).where(
                TherapistDigestPreference.enabled == 1,
                TherapistDigestPreference.admin_id.in_(list(settings.ADMIN_IDS)),
            )).all()
            for row in rows:
                pref = _snapshot(row, row.kind)
                due = recent_due(pref, now)
                start, end = report_period(pref, due)
                if (due.timestamp() >= pref.activated_at and due <= now < deadline(pref, due)
                        and (pref.last_period is None or pref.last_period < start.date().isoformat())):
                    result.append((row.admin_id, pref, due, start, end))
        return result

    def _enqueue(self, admin_id, pref, due, start, messages):
        authorize(admin_id)
        now = self._now()
        period = start.date().isoformat()
        with self.db.get_session() as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = session.get(TherapistDigestPreference, (admin_id, pref.kind))
            if (row is None or not row.enabled or row.version != pref.version
                    or (row.last_period is not None and row.last_period >= period)
                    or due.timestamp() < row.activated_at or not due <= now < deadline(pref, due)):
                return False
            for part, text in enumerate(messages):
                self.notifications.enqueue(
                    f"therapist_digest:{admin_id}:{pref.kind}:{period}:{pref.version}:{part}",
                    admin_id, text, session=session,
                )
            row.last_period, row.last_expires_at = period, int(deadline(pref, due).timestamp())
            session.commit()
            return True

    async def run_due(self):
        """A bounded scan; no settings means no Calendar calls or notifications."""
        if self._running.locked():
            return 0
        async with self._running:
            now, count, rendered = self._now(), 0, {}
            try:
                pending = self._pending(now)
            except Exception as error:
                logger.warning("therapist_digest_scan_failed type=%s", type(error).__name__)
                return 0
            for admin_id, pref, due, start, end in pending:
                try:
                    cache_key = (pref.kind, start, end)
                    if cache_key not in rendered:
                        rendered[cache_key] = await self._render(pref.kind, start, end, now)
                    if self._enqueue(admin_id, pref, due, start, rendered[cache_key]):
                        count += 1
                except Exception as error:
                    # API errors may contain client names/URLs. Do not log their text.
                    logger.warning("therapist_digest_prepare_failed type=%s", type(error).__name__)
            return count

    async def validate_delivery(self, item):
        """Fail closed for changed settings, removed admins and expired summaries."""
        match = KEY_PATTERN.fullmatch(item.get("key", ""))
        if match is None:
            return False
        admin, kind, period, version, part = match.groups()
        admin = int(admin)
        if (admin not in settings.ADMIN_IDS or item.get("recipient_id") != admin
                or item.get("subject_id") is not None or int(part) >= MAX_PARTS):
            return False
        with self.db.get_session() as session:
            row = session.get(TherapistDigestPreference, (admin, kind))
            return bool(row and row.enabled and row.version == version and row.last_period == period
                        and row.last_expires_at is not None and self.clock() < row.last_expires_at)
