"""SQLAlchemy models and metadata for the bot database."""

import datetime
import time

from sqlalchemy import BigInteger, CheckConstraint, Column, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import declarative_base

from .reminder_types import ReminderHours
from .reminder_settings import DEFAULT_REMINDER_HOURS


Base = declarative_base()


class Client(Base):
    """Модель для хранения данных о клиентах."""
    __tablename__ = 'clients'
    chat_id = Column(BigInteger, primary_key=True)
    name = Column(String, nullable=False)
    telegram_contact = Column(String, nullable=True)
    reminder_hours = Column(
        ReminderHours().evaluates_none(), nullable=True,
        default=DEFAULT_REMINDER_HOURS, server_default=str(DEFAULT_REMINDER_HOURS),
    )
    second_reminder_hours = Column(ReminderHours, nullable=True)
    timezone_name = Column(String(64), nullable=True)
    # Separate from reminders before an already booked meeting. NULL is opt-out.
    next_booking_hours = Column(Integer().evaluates_none(), nullable=True, default=24, server_default="24")
    next_booking_since = Column(BigInteger, nullable=False, default=lambda: int(time.time()), server_default="0")

    def __repr__(self):
        return f"<Client(chat_id={self.chat_id})>"


class ClientArchive(Base):
    """Organizational state only; restored rows retain their concurrency version."""
    __tablename__ = "client_archives"
    chat_id = Column(BigInteger, primary_key=True)
    archived = Column(Integer, nullable=False)
    version = Column(String(32), nullable=False)
    updated_at = Column(BigInteger, nullable=False)
    updated_by = Column(BigInteger, nullable=False)
    __table_args__ = (
        CheckConstraint("chat_id > 0", name="ck_client_archives_chat_id"),
        CheckConstraint("archived IN (0, 1)", name="ck_client_archives_archived"),
        CheckConstraint("length(version) = 32", name="ck_client_archives_version"),
        CheckConstraint("updated_at >= 0", name="ck_client_archives_updated_at"),
        CheckConstraint("updated_by > 0", name="ck_client_archives_updated_by"),
    )


class ClientSessionLink(Base):
    """Private permanent invitation; keep a version tombstone after removal."""
    __tablename__ = "client_session_links"
    chat_id = Column(BigInteger, primary_key=True)
    url = Column(String(512), nullable=True)
    session_key = Column(String(24), nullable=True, unique=True)
    version = Column(String(32), nullable=False)
    updated_at = Column(BigInteger, nullable=False)
    updated_by = Column(BigInteger, nullable=False)


class ClientBookingState(Base):
    """Lifetime first-booking marker, independent of cancellable appointments."""
    __tablename__ = "client_booking_state"
    chat_id = Column(BigInteger, primary_key=True)
    first_operation = Column(String(64), nullable=True)
    setup_token = Column(String(32), nullable=True, unique=True)
    created_at = Column(BigInteger, nullable=False)


class BlockedUser(Base):
    """Блокировка независима от профиля: удаление клиента её не снимает."""
    __tablename__ = "blocked_users"
    chat_id = Column(BigInteger, primary_key=True)
    blocked_by = Column(BigInteger, nullable=False)
    blocked_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.datetime.now(datetime.timezone.utc),
    )


class PendingReschedule(Base):
    """Durable intent while a booking is moved between two calendar events."""
    __tablename__ = "pending_reschedules"
    chat_id = Column(BigInteger, primary_key=True)
    payload = Column(Text, nullable=False)


class PendingRecurringOperation(Base):
    """Durable recurring cancellation or replacement, retained until reconciled."""
    __tablename__ = "pending_recurring_operations"
    chat_id = Column(BigInteger, primary_key=True)
    kind = Column(String(16), nullable=False)
    payload = Column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("kind IN ('cancellation', 'replacement')", name="ck_pending_recurring_kind"),
    )


class RecurringBooking(Base):
    """Модель для хранения регулярных (повторяющихся) записей."""
    __tablename__ = 'recurring_bookings'
    id = Column(Integer, primary_key=True, autoincrement=True)
    chat_id = Column(BigInteger, nullable=False)
    day_of_week = Column(Integer, nullable=False)  # 0=Понедельник, 1=Вторник, ... 6=Воскресенье
    time = Column(String, nullable=False)  # Время в формате "ЧЧ:ММ"
    interval_weeks = Column(Integer, nullable=False, default=1, server_default="1")
    anchor_date = Column(String(10), nullable=True)  # First primary slot, YYYY-MM-DD.
    second_day_of_week = Column(Integer, nullable=True)
    second_time = Column(String, nullable=True)

    def __repr__(self):
        return f"<RecurringBooking(chat_id={self.chat_id}, day={self.day_of_week}, time='{self.time}')>"


RECURRING_BOOKING_CHAT_ID_INDEX = Index(
    "uq_recurring_bookings_chat_id",
    RecurringBooking.chat_id,
    unique=True,
)


class SentReminder(Base):
    """Фиксирует отправленные напоминания, чтобы не дублировать их при проверках."""
    __tablename__ = 'sent_reminders'
    event_id = Column(String, primary_key=True)
    chat_id = Column(BigInteger, primary_key=True)
    reminder_hours = Column(ReminderHours, primary_key=True)
    # NULL only for pre-upgrade receipts; bind conservatively on first observation.
    occurrence_start = Column(String(40), nullable=True)
    sent_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.datetime.now(datetime.timezone.utc)
    )
    __table_args__ = (Index("ix_sent_reminders_client", "chat_id"),)


class RecurringBookingNotice(Base):
    """Фиксирует уведомление о проблеме регулярной записи на конкретную дату."""
    __tablename__ = 'recurring_booking_notices'
    subscription_id = Column(Integer, primary_key=True)
    target_date = Column(String, primary_key=True)
    reason = Column(String, nullable=False)
    notified_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.datetime.now(datetime.timezone.utc)
    )


class RecurringBookingSkip(Base):
    """Дата регулярного правила, которую пользователь отменил намеренно."""
    __tablename__ = 'recurring_booking_skips'
    subscription_id = Column(Integer, primary_key=True)
    target_date = Column(String, primary_key=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.datetime.now(datetime.timezone.utc)
    )


class Broadcast(Base):
    """Сохранённая массовая рассылка."""
    __tablename__ = "broadcasts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    admin_chat_id = Column(BigInteger, nullable=False)
    message_text = Column(Text, nullable=False)
    status = Column(String, nullable=False, default="pending")
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.datetime.now(datetime.timezone.utc),
    )
    completed_at = Column(DateTime(timezone=True), nullable=True)


class BroadcastRecipient(Base):
    """Состояние доставки рассылки одному получателю."""
    __tablename__ = "broadcast_recipients"
    broadcast_id = Column(Integer, primary_key=True)
    chat_id = Column(BigInteger, primary_key=True)
    status = Column(String, nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(String, nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.datetime.now(datetime.timezone.utc),
        onupdate=lambda: datetime.datetime.now(datetime.timezone.utc),
    )
    __table_args__ = (Index("ix_broadcast_recipients_client", "chat_id"),)


BROADCAST_STATUS_INDEX = Index("ix_broadcasts_status", Broadcast.status)
BROADCAST_RECIPIENT_STATUS_INDEX = Index(
    "ix_broadcast_recipients_broadcast_status",
    BroadcastRecipient.broadcast_id,
    BroadcastRecipient.status,
)


class NotificationOutbox(Base):
    """Durable, deduplicated business notification; timestamps are UTC epochs."""
    __tablename__ = "notification_outbox"
    key = Column(String(512), primary_key=True)
    recipient_id = Column(BigInteger, nullable=False)
    subject_id = Column(BigInteger, nullable=True)
    recipient_is_client = Column(Integer, nullable=False, default=0)
    kind = Column(String(48), nullable=False)
    text = Column(Text, nullable=False)
    markup_json = Column(Text, nullable=True)
    status = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    due_at = Column(BigInteger, nullable=False)
    lease_until = Column(BigInteger, nullable=True)
    lease_token = Column(String(32), nullable=True)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)
    error_category = Column(String(32), nullable=True)


Index("ix_notification_outbox_due", NotificationOutbox.status, NotificationOutbox.due_at)
Index("ix_notification_outbox_subject", NotificationOutbox.subject_id)
Index("ix_notification_outbox_recipient", NotificationOutbox.recipient_id)
Index("ix_notification_outbox_recipient_status", NotificationOutbox.recipient_id, NotificationOutbox.status)


class WaitlistSubscription(Base):
    """One explicit, expiring availability notification preference per client."""
    __tablename__ = "waitlist_subscriptions"
    chat_id = Column(BigInteger, primary_key=True)
    generation = Column(String(32), nullable=False)
    weekdays_mask = Column(Integer, nullable=False)
    start_minute = Column(Integer, nullable=False)
    end_minute = Column(Integer, nullable=False)
    expires_at = Column(BigInteger, nullable=False)
    last_alert_at = Column(BigInteger, nullable=True)


class WaitlistOffer(Base):
    """Typed validation context for an outbox offer, without booking authority."""
    __tablename__ = "waitlist_offers"
    notification_key = Column(String(512), primary_key=True)
    chat_id = Column(BigInteger, nullable=False)
    generation = Column(String(32), nullable=False)
    event_id = Column(String, nullable=False)
    start_iso = Column(String, nullable=False)
    end_iso = Column(String, nullable=False)


Index("ix_waitlist_subscriptions_expiry", WaitlistSubscription.expires_at)
Index("ix_waitlist_offers_chat", WaitlistOffer.chat_id)


class RecurringPause(Base):
    """Date-bounded recurring suppression and a fixed, confirmed release journal."""
    __tablename__ = "recurring_pauses"
    chat_id = Column(BigInteger, primary_key=True)
    rule_id = Column(Integer, nullable=False)
    rule_day = Column(Integer, nullable=False)
    rule_time = Column(String, nullable=False)
    from_on = Column(String(10), nullable=False)
    resume_on = Column(String(10), nullable=False)
    operation = Column(String(32), nullable=False)
    phase = Column(String(16), nullable=False)
    payload = Column(Text, nullable=False)


Index("ix_recurring_pauses_recovery", RecurringPause.phase, RecurringPause.resume_on)


class TherapistAbsence(Base):
    """Inclusive local calendar dates unavailable for new appointments."""
    __tablename__ = "therapist_absences"
    id = Column(Integer, primary_key=True)
    from_on = Column(String(10), nullable=False)
    through_on = Column(String(10), nullable=False)
    created_by = Column(BigInteger, nullable=False)
    created_at = Column(BigInteger, nullable=False)


Index("ix_therapist_absences_dates", TherapistAbsence.from_on, TherapistAbsence.through_on)


class AppointmentActivity(Base):
    """Minimal idempotent lifecycle history; no free text or contact details."""
    __tablename__ = "appointment_activity"
    key = Column(String(512), primary_key=True)
    chat_id = Column(BigInteger, nullable=False)
    action = Column(String(32), nullable=False)
    event_id = Column(String(255), nullable=True)
    old_start = Column(String(64), nullable=True)
    new_start = Column(String(64), nullable=True)
    created_at = Column(BigInteger, nullable=False)


Index("ix_appointment_activity_client_created", AppointmentActivity.chat_id, AppointmentActivity.created_at)
Index("ix_appointment_activity_created", AppointmentActivity.created_at)


class TherapistDigestPreference(Base):
    """Per-therapist digest settings and durable last-enqueued period."""
    __tablename__ = "therapist_digest_preferences"
    __table_args__ = (
        CheckConstraint("enabled IN (0, 1)", name="ck_therapist_digest_enabled"),
        CheckConstraint("minute BETWEEN 0 AND 1439", name="ck_therapist_digest_minute"),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_therapist_digest_weekday"),
        CheckConstraint("month_day IN (0, 1)", name="ck_therapist_digest_month_day"),
        CheckConstraint(
            "kind IN ('day', 'week_plan', 'week_result', 'month_result')",
            name="ck_therapist_digest_kind",
        ),
    )
    admin_id = Column(BigInteger, primary_key=True)
    kind = Column(String(24), primary_key=True)
    enabled = Column(Integer, nullable=False)
    minute = Column(Integer, nullable=False)
    weekday = Column(Integer, nullable=False)
    month_day = Column(Integer, nullable=False)  # 0: last day; 1: first day.
    version = Column(String(32), nullable=False)
    activated_at = Column(BigInteger, nullable=False)
    last_period = Column(String(10), nullable=True)
    last_expires_at = Column(BigInteger, nullable=True)


class SessionAttendance(Base):
    """Explicit no-show exceptions for exact Calendar instances; no client text."""
    __tablename__ = "session_attendance"
    __table_args__ = (
        CheckConstraint("no_show IN (0, 1)", name="ck_session_attendance_no_show"),
        CheckConstraint("marked_by > 0", name="ck_session_attendance_marked_by"),
        CheckConstraint("marked_at >= 0", name="ck_session_attendance_marked_at"),
        CheckConstraint("chat_id IS NULL OR chat_id > 0", name="ck_session_attendance_chat_id"),
        CheckConstraint("start_iso < end_iso", name="ck_session_attendance_interval"),
        CheckConstraint("length(identity) = 64", name="ck_session_attendance_identity"),
        CheckConstraint("length(version) = 32", name="ck_session_attendance_version"),
    )
    calendar_key = Column(String(1024), primary_key=True)
    event_id = Column(String(1024), primary_key=True)
    start_iso = Column(String(40), nullable=False)
    end_iso = Column(String(40), nullable=False)
    identity = Column(String(64), nullable=False)
    chat_id = Column(BigInteger, nullable=True)
    no_show = Column(Integer, nullable=False)
    version = Column(String(32), nullable=False)
    marked_by = Column(BigInteger, nullable=False)
    marked_at = Column(BigInteger, nullable=False)


Index("ix_session_attendance_client", SessionAttendance.chat_id)


class TherapyCardFields:
    """Shared columns; goals and practices have independent tables/identities."""
    goal_id = Column(String(32), primary_key=True)
    chat_id = Column(BigInteger, nullable=False)
    generation = Column(String(32), nullable=False)
    title = Column(String(80), nullable=False)
    description = Column(Text, nullable=False)
    created_by = Column(BigInteger, nullable=False)
    created_role = Column(String(16), nullable=False)
    updated_by = Column(BigInteger, nullable=False)
    version = Column(String(32), nullable=False)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)


class TherapyGoal(TherapyCardFields, Base):
    """Shared text, not a clinical status or an approval workflow."""
    __tablename__ = "therapy_goals"
    __table_args__ = (
        CheckConstraint("created_role IN ('client', 'therapist')", name="ck_therapy_goal_author"),
        Index("ix_therapy_goals_client", "chat_id", "created_at", "goal_id"),
    )


class TherapyPractice(TherapyCardFields, Base):
    __tablename__ = "therapy_practices"
    __table_args__ = (
        CheckConstraint("created_role IN ('client', 'therapist')", name="ck_therapy_practice_author"),
        Index("ix_therapy_practices_client", "chat_id", "created_at", "goal_id"),
    )


class TherapyReminderFields:
    chat_id = Column(BigInteger, primary_key=True)
    generation = Column(String(32), nullable=False)
    version = Column(String(32), nullable=False)
    weekdays_mask = Column(Integer, nullable=False, default=0, server_default="0")
    minute = Column(Integer, nullable=False, default=660, server_default="660")
    timezone_name = Column(String(64), nullable=False)
    next_due_at = Column(BigInteger, nullable=True)
    last_local_date = Column(String(10), nullable=True)


class GoalReminderPreference(TherapyReminderFields, Base):
    """One opt-in, local-time reminder for all of a client's goals."""
    __tablename__ = "goal_reminder_preferences"
    __table_args__ = (
        CheckConstraint("weekdays_mask BETWEEN 0 AND 127", name="ck_goal_reminder_days"),
        CheckConstraint("minute BETWEEN 0 AND 1439", name="ck_goal_reminder_minute"),
        Index("ix_goal_reminder_due", "next_due_at"),
    )


class PracticeReminderPreference(TherapyReminderFields, Base):
    __tablename__ = "practice_reminder_preferences"
    __table_args__ = (
        CheckConstraint("weekdays_mask BETWEEN 0 AND 127", name="ck_practice_reminder_days"),
        CheckConstraint("minute BETWEEN 0 AND 1439", name="ck_practice_reminder_minute"),
        Index("ix_practice_reminder_due", "next_due_at"),
    )


class MeetingHistoryProfile(Base):
    """Import epoch; a deleted and re-created profile cannot inherit old history."""
    __tablename__ = "meeting_history_profiles"
    chat_id = Column(BigInteger, primary_key=True)
    legacy_import_allowed = Column(Integer, nullable=False)
    created_at = Column(BigInteger, nullable=False)
    generation = Column(String(32), nullable=False)
    revision = Column(Integer, nullable=False, default=0, server_default="0")


class MeetingRecord(Base):
    """One logical meeting, independent from Calendar's reusable free-slot ID."""
    __tablename__ = "meeting_records"
    meeting_id = Column(String(32), primary_key=True)
    chat_id = Column(BigInteger, nullable=False)
    calendar_key = Column(String(1024), nullable=False)
    event_id = Column(String(2048), nullable=False)
    start_iso = Column(String(40), nullable=False)
    end_iso = Column(String(40), nullable=True)
    identity = Column(String(64), nullable=True)
    recurring = Column(Integer, nullable=False)
    state = Column(String(16), nullable=False)
    source = Column(String(16), nullable=False)
    actor = Column(String(16), nullable=False)
    reason = Column(String(500), nullable=True)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)
    __table_args__ = (
        CheckConstraint("state IN ('pending', 'scheduled', 'cancelled', 'uncertain')", name="ck_meeting_records_state"),
        CheckConstraint("recurring IN (0, 1)", name="ck_meeting_records_recurring"),
        Index("ix_meeting_records_client_start", "chat_id", "start_iso", "meeting_id"),
        Index("ix_meeting_records_occurrence", "chat_id", "calendar_key", "event_id", "start_iso"),
        Index("ix_meeting_records_ended", "state", "end_iso"),
    )


class MeetingHistoryChange(Base):
    """Minimal durable intent and confirmed change; payload contains no raw event."""
    __tablename__ = "meeting_history_changes"
    operation_id = Column(String(512), primary_key=True)
    meeting_id = Column(String(32), nullable=False)
    chat_id = Column(BigInteger, nullable=False)
    action = Column(String(24), nullable=False)
    phase = Column(String(16), nullable=False)
    actor = Column(String(16), nullable=False)
    actor_id = Column(BigInteger, nullable=True)
    reason = Column(String(500), nullable=True)
    payload = Column(Text, nullable=False)
    created_at = Column(BigInteger, nullable=False)
    confirmed_at = Column(BigInteger, nullable=True)
    sequence = Column(Integer, nullable=False)
    __table_args__ = (
        CheckConstraint("phase IN ('pending', 'applied', 'aborted')", name="ck_meeting_history_changes_phase"),
        Index("ix_meeting_history_changes_meeting", "meeting_id", "sequence"),
        Index("ix_meeting_history_changes_client", "chat_id"),
        Index("ix_meeting_history_changes_pending", "phase", "created_at", "operation_id"),
    )
