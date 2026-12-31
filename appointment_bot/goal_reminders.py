"""Opt-in, content-free reminders. No Calendar access or historical catch-up."""

import datetime as dt
import re
import secrets
import time

import pytz
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup

from .client_timezones import parse_saved_timezone, timezone_for
from .database_models import Client, BlockedUser, MeetingHistoryProfile, NotificationOutbox
from .therapy_goals import GoalRejected, authorize, begin_write, profile, models_for

KIND = "therapy_goals"
EXPIRY = 3600
TEXT = "🔔 Ваше напоминание\n\nЕсли сейчас удобно, можно вернуться к целям терапии."
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
ALL_DAYS_MASK = (1 << len(WEEKDAYS)) - 1


def format_schedule(mask: int, minute: int) -> str:
    """Describe an enabled reminder in the client's local time."""
    clock = f"{minute // 60:02d}:{minute % 60:02d}"
    if mask == ALL_DAYS_MASK:
        return f"каждый день в {clock}"
    days = ", ".join(day for i, day in enumerate(WEEKDAYS) if mask & (1 << i))
    return f"{days}, {clock}"


def next_due(mask, minute, zone, now, *, exclude_date=None):
    if not mask:
        return None
    timezone = timezone_for(zone)
    today = dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(timezone).date()
    # Two weeks cover skipping the next selected weekday even after crossing
    # the date line, when the reserved local date can still be in the future.
    for offset in range(15):
        day = today + dt.timedelta(days=offset)
        if day.isoformat() == exclude_date or not mask & (1 << day.weekday()):
            continue
        wall = dt.datetime.combine(day, dt.time(*divmod(minute, 60)))
        if hasattr(timezone, "localize"):
            # Gap: first valid minute after it. Fold: first occurrence only.
            for _ in range(181):
                try:
                    candidate = timezone.localize(wall, is_dst=None)
                    break
                except pytz.AmbiguousTimeError:
                    candidate = min((timezone.localize(wall, is_dst=True), timezone.localize(wall, is_dst=False)),
                                    key=lambda value: value.timestamp())
                    break
                except pytz.NonExistentTimeError:
                    wall += dt.timedelta(minutes=1)
            else:
                continue
        else:
            candidate = wall.replace(tzinfo=timezone)
        if candidate.timestamp() > now:
            return int(candidate.timestamp())
    raise GoalRejected("Не удалось рассчитать напоминание. Выберите другое время.")


def _suppress(session, preference, now, kind="goals"):
    chat_id = preference.chat_id
    if preference.last_local_date:
        # Release a day's reservation only with proof that delivery never began.
        # The caller's writer transaction also excludes a concurrent queue claim.
        prefix = f"therapy_{kind}:{chat_id}:{preference.generation}:{preference.version}:"
        key = session.execute(select(NotificationOutbox.key).where(
            NotificationOutbox.recipient_id == chat_id, NotificationOutbox.kind == "therapy_" + kind,
            NotificationOutbox.key.startswith(prefix), NotificationOutbox.status == "pending",
            NotificationOutbox.attempts == 0, NotificationOutbox.lease_token.is_(None),
            NotificationOutbox.lease_until.is_(None),
        ).order_by(NotificationOutbox.created_at.desc(), NotificationOutbox.key.desc()).limit(1)).scalar_one_or_none()
        if key is not None:
            match = re.fullmatch(re.escape(prefix) + r"([0-9]{1,12})", key)
            if match is not None and int(match[1]) <= now:
                day = dt.datetime.fromtimestamp(int(match[1]), dt.timezone.utc).astimezone(
                    timezone_for(preference.timezone_name)).date().isoformat()
                if day == preference.last_local_date:
                    preference.last_local_date = None
    session.execute(update(NotificationOutbox).where(
        NotificationOutbox.recipient_id == chat_id, NotificationOutbox.kind == "therapy_" + kind,
        NotificationOutbox.status.in_(("pending", "sending")),
    ).values(status="suppressed", text="", markup_json=None, lease_token=None, lease_until=None,
             updated_at=now, error_category="preference_changed"))


def read_preference(db, actor_id, *, kind="goals", client_id=None, expected_generation=None):
    admin = client_id is not None
    target = client_id if admin else actor_id
    authorize(actor_id, target, admin=admin)
    _, preference_model = models_for(kind)
    try:
        with db.get_session() as session:
            owner = profile(session, target, expected=expected_generation, admin=admin)
            zone = parse_saved_timezone(owner.timezone_name)
            if zone is None:
                raise GoalRejected("Выберите часовой пояс заново в настройках профиля.")
            row = session.get(preference_model, target)
            if row is not None and row.generation != owner.generation:
                raise GoalRejected("Настройка недоступна. Откройте профиль заново.")
            return dict(generation=owner.generation, version=row.version if row else None,
                        mask=row.weekdays_mask if row else 0, minute=row.minute if row else 660, zone=zone,
                        next_due_at=row.next_due_at if row else None)
    except SQLAlchemyError:
        raise GoalRejected("Не удалось прочитать напоминания. Попробуйте позже.") from None


def set_preference(db, actor_id, *, generation, version, mask, minute, now=None, kind="goals",
                   client_id=None, expected_zone=None):
    admin = client_id is not None
    target = client_id if admin else actor_id
    authorize(actor_id, target, admin=admin)
    _, preference_model = models_for(kind)
    if type(mask) is not int or not 0 <= mask <= ALL_DAYS_MASK or type(minute) is not int or not 0 <= minute < 1440:
        raise GoalRejected("Выберите дни и время от 00:00 до 23:59.")
    now = int(time.time() if now is None else now)
    try:
        with db.get_session() as session, session.begin():
            begin_write(session)
            owner = profile(session, target, expected=generation, admin=admin)
            zone = parse_saved_timezone(owner.timezone_name)
            if zone is None:
                raise GoalRejected("Выберите часовой пояс заново в настройках профиля.")
            if expected_zone is not None and zone != expected_zone:
                raise GoalRejected("Часовой пояс изменился. Откройте напоминания и выберите время заново.")
            row = session.get(preference_model, target)
            if (row is None and version is not None) or (row is not None and (row.version != version or row.generation != generation)):
                raise GoalRejected("Настройка уже изменилась. Откройте напоминания заново.")
            if row is None:
                row = preference_model(chat_id=target, generation=generation)
            elif (row.weekdays_mask == mask and row.minute == minute and row.timezone_name == zone
                  and (row.next_due_at is not None) == bool(mask)):
                # A due or queued reminder still belongs to this unchanged schedule.
                return
            _suppress(session, row, now, kind)
            row.weekdays_mask, row.minute, row.timezone_name = mask, minute, zone
            row.version, row.next_due_at = secrets.token_hex(16), next_due(
                mask, minute, zone, now, exclude_date=row.last_local_date)
            session.add(row)
    except SQLAlchemyError:
        raise GoalRejected("Не удалось подтвердить настройку. Откройте напоминания и проверьте результат.") from None


def timezone_changed(session, chat_id, zone, *, now=None):
    """Called in the existing timezone transaction; never sends or opts in."""
    now = int(time.time() if now is None else now)
    for kind in ("goals", "practices"):
        _, preference_model = models_for(kind)
        row = session.get(preference_model, chat_id)
        if row is not None and row.timezone_name != zone:
            _suppress(session, row, now, kind)
            row.timezone_name, row.version = zone, secrets.token_hex(16)
            row.next_due_at = next_due(row.weekdays_mask, row.minute, zone, now, exclude_date=row.last_local_date)


class GoalReminderService:
    """Shared delivery engine; each category owns a separate preference and queue."""
    def __init__(self, db, notifications, *, clock=time.time, kind="goals"):
        self.card_model, self.preference_model = models_for(kind)
        self.kind, self.namespace = kind, "therapy_" + kind
        self.db, self.notifications, self.clock = db, notifications, clock
        notifications.register_validator(self.namespace, self.validate)

    async def scan(self):
        now = int(self.clock())
        card_model, preference_model = self.card_model, self.preference_model
        # Empty queues remain read-only. Bounded indexed candidate selection.
        with self.db.get_session() as session:
            ids = [row[0] for row in session.query(preference_model.chat_id).filter(
                preference_model.next_due_at <= now,
            ).order_by(preference_model.next_due_at, preference_model.chat_id).limit(50)]
        count = 0
        for chat_id in ids:
            with self.db.get_session() as session, session.begin():
                begin_write(session)
                # Read preferences plus current owner/access evidence in one
                # writer-protected snapshot. Never load client contact/name or
                # card texts just to decide whether a neutral reminder is due.
                snapshot = session.query(
                    preference_model,
                    Client.timezone_name.label("current_timezone"),
                    MeetingHistoryProfile.generation.label("current_generation"),
                    select(BlockedUser.chat_id).where(
                        BlockedUser.chat_id == chat_id).exists().label("blocked"),
                    select(card_model.goal_id).where(
                        card_model.chat_id == chat_id,
                        card_model.generation == MeetingHistoryProfile.generation,
                    ).exists().label("has_cards"),
                ).select_from(preference_model).outerjoin(
                    Client, Client.chat_id == preference_model.chat_id,
                ).outerjoin(
                    MeetingHistoryProfile, MeetingHistoryProfile.chat_id == Client.chat_id,
                ).filter(preference_model.chat_id == chat_id).one_or_none()
                row = snapshot[0] if snapshot is not None else None
                if row is None or row.next_due_at is None or row.next_due_at > now:
                    continue
                if snapshot.current_generation != row.generation or not row.weekdays_mask:
                    row.next_due_at = None
                    continue
                zone = parse_saved_timezone(snapshot.current_timezone)
                if zone is None:
                    # Invalid stored zone is not permission to guess a time.
                    row.next_due_at = now + 86400
                    continue
                if row.timezone_name != zone:
                    timezone_changed(session, chat_id, zone, now=now)
                    continue
                due = row.next_due_at
                row.next_due_at = next_due(row.weekdays_mask, row.minute, zone, now, exclude_date=row.last_local_date)
                day = dt.datetime.fromtimestamp(due, dt.timezone.utc).astimezone(timezone_for(zone)).date().isoformat()
                if now - due > EXPIRY or row.last_local_date == day or not snapshot.has_cards or snapshot.blocked:
                    continue
                key = f"{self.namespace}:{chat_id}:{row.generation}:{row.version}:{due}"
                text = TEXT if self.kind == "goals" else (
                    "🔔 Ваше напоминание\n\nЕсли сейчас удобно, можно открыть раздел «Между встречами».")
                label = "🎯 Открыть цели" if self.kind == "goals" else "🌱 Между встречами"
                self.notifications.enqueue(key, chat_id, text, subject_id=chat_id, session=session,
                    reply_markup=InlineKeyboardMarkup([
                        [Button(label, callback_data=f"{self.namespace}:open")],
                        [Button("⚙️ Настроить напоминания", callback_data=f"{self.namespace}:preferences")],
                    ]))
                row.last_local_date = day
                count += 1
        return count

    async def validate(self, notification):
        match = re.fullmatch(re.escape(self.namespace) + r":([1-9][0-9]{0,18}):([a-f0-9]{32}):([a-f0-9]{32}):([0-9]{1,12})", notification["key"])
        if match is None or int(match[1]) != notification["recipient_id"]:
            return False
        now, chat_id, due = int(self.clock()), int(match[1]), int(match[4])
        if not due <= now <= due + EXPIRY:
            return False
        with self.db.get_session() as session:
            pref, card = self.preference_model, self.card_model
            # One current database snapshot; no profile/contact or card text is
            # loaded, and nothing is cached between delivery attempts.
            row = session.query(
                pref.weekdays_mask, pref.generation, pref.version, pref.timezone_name,
                Client.timezone_name.label("current_timezone"),
                MeetingHistoryProfile.generation.label("current_generation"),
                select(BlockedUser.chat_id).where(BlockedUser.chat_id == chat_id).exists().label("blocked"),
                select(card.goal_id).where(
                    card.chat_id == chat_id,
                    card.generation == MeetingHistoryProfile.generation,
                ).exists().label("has_cards"),
            ).select_from(pref).join(Client, Client.chat_id == pref.chat_id).join(
                MeetingHistoryProfile, MeetingHistoryProfile.chat_id == pref.chat_id,
            ).filter(pref.chat_id == chat_id).one_or_none()
            if (row is None or not row.weekdays_mask
                    or row.generation != match[2] or row.current_generation != match[2] or row.version != match[3]
                    or parse_saved_timezone(row.current_timezone) != row.timezone_name or row.blocked):
                return False
            # Do not replay yesterday's reminder after a timezone/day boundary.
            timezone = timezone_for(row.timezone_name)
            if dt.datetime.fromtimestamp(now, dt.timezone.utc).astimezone(timezone).date() != dt.datetime.fromtimestamp(due, dt.timezone.utc).astimezone(timezone).date():
                return False
            return row.has_cards
