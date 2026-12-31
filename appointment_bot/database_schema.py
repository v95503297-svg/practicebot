"""Stdlib-only, revision-aware backup schema contract (never import settings).

Each entry lists columns introduced by that revision, including nullable fields
used by the runtime. Older backups are checked against their own revision, not
today's ORM metadata. Tests bind this ledger to every migration and current models.
"""


SCHEMA_CHANGES = (
    ("0001_initial", {
        "clients": "chat_id name telegram_contact reminder_hours",
        "recurring_bookings": "id chat_id day_of_week time",
        "sent_reminders": "event_id chat_id reminder_hours sent_at",
        "recurring_booking_notices": "subscription_id target_date reason notified_at",
    }),
    ("0002_persistent_broadcasts", {
        "broadcasts": "id admin_chat_id message_text status created_at completed_at",
        "broadcast_recipients": "broadcast_id chat_id status attempts last_error updated_at",
    }),
    ("0003_recurring_booking_skips", {
        "recurring_booking_skips": "subscription_id target_date created_at",
    }),
    ("0004_user_blocks", {"blocked_users": "chat_id blocked_by blocked_at"}),
    ("0005_pending_reschedules", {"pending_reschedules": "chat_id payload"}),
    ("0006_notification_outbox", {
        "notification_outbox": "key recipient_id subject_id recipient_is_client kind text markup_json "
                               "status attempts due_at lease_until lease_token created_at updated_at error_category",
    }),
    ("0007_waitlist", {
        "waitlist_subscriptions": "chat_id generation weekdays_mask start_minute end_minute expires_at last_alert_at",
        "waitlist_offers": "notification_key chat_id generation event_id start_iso end_iso",
    }),
    ("0008_notification_indexes", {}),
    ("0009_recurring_pauses", {
        "recurring_pauses": "chat_id rule_id rule_day rule_time from_on resume_on operation phase payload",
    }),
    ("0010_recurring_frequency", {
        "recurring_bookings": "interval_weeks anchor_date second_day_of_week second_time",
    }),
    ("0011_therapist_workspace", {
        "therapist_absences": "id from_on through_on created_by created_at",
        "appointment_activity": "key chat_id action event_id old_start new_start created_at",
    }),
    ("0012_client_session_links", {
        "client_session_links": "chat_id url session_key version updated_at updated_by",
        "client_booking_state": "chat_id first_operation setup_token created_at",
    }),
    ("0013_therapist_digests", {
        "therapist_digest_preferences": "admin_id kind enabled minute weekday month_day version activated_at "
                                        "last_period last_expires_at",
    }),
    ("0014_session_attendance", {
        "session_attendance": "calendar_key event_id start_iso end_iso identity chat_id no_show version marked_by marked_at",
    }),
    ("0015_second_reminder", {"clients": "second_reminder_hours"}),
    ("0016_client_archives", {"client_archives": "chat_id archived version updated_at updated_by"}),
    ("0017_short_reminders", {}),
    ("0018_query_indexes", {}),
    ("0019_recurring_operations", {"pending_recurring_operations": "chat_id kind payload"}),
    ("0020_reminder_occurrences", {"sent_reminders": "occurrence_start"}),
    ("0021_meeting_history", {
        "meeting_history_profiles": "chat_id legacy_import_allowed created_at generation revision",
        "meeting_records": "meeting_id chat_id calendar_key event_id start_iso end_iso identity recurring state source actor reason created_at updated_at",
        "meeting_history_changes": "operation_id meeting_id chat_id action phase actor actor_id reason payload created_at confirmed_at sequence",
    }),
    ("0022_client_timezones", {"clients": "timezone_name"}),
    ("0023_next_booking_reminders", {"clients": "next_booking_hours next_booking_since"}),
    ("0024_therapy_goals", {
        "therapy_goals": "goal_id chat_id generation title description created_by created_role updated_by version created_at updated_at",
        "goal_reminder_preferences": "chat_id generation version weekdays_mask minute timezone_name next_due_at last_local_date",
    }),
    ("0025_therapy_practices", {
        "therapy_practices": "goal_id chat_id generation title description created_by created_role updated_by version created_at updated_at",
        "practice_reminder_preferences": "chat_id generation version weekdays_mask minute timezone_name next_due_at last_local_date",
    }),
)


def schema_for_revision(revision):
    """Return independent sets, or reject an unknown version without echoing it."""
    result = {}
    for current, changes in SCHEMA_CHANGES:
        for table, columns in changes.items():
            result.setdefault(table, set()).update(columns.split())
        if current == revision:
            return result
    raise ValueError("Неизвестная ревизия схемы резервной копии.")


LATEST_REVISION = SCHEMA_CHANGES[-1][0]
LATEST_TABLES = frozenset(schema_for_revision(LATEST_REVISION))


def validate_schema(connection, extra_required_tables=()):
    """Validate a SQLite connection without modifying it or reading row payloads.

Unversioned legacy files must contain clients(chat_id,name). Optional original
tables must be structurally usable by migration0001. Later feature tables without
their version are not legacy: blindly upgrading them would fail or lose recovery
semantics. Explicit required_tables can strengthen, never bypass, this contract.
"""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    initial = schema_for_revision("0001_initial")
    latest = schema_for_revision(LATEST_REVISION)
    legacy = "alembic_version" not in tables
    if not legacy:
        versions = connection.execute("SELECT version_num FROM alembic_version LIMIT 2").fetchall()
        if len(versions) != 1:
            raise ValueError("В резервной копии должна быть одна ревизия схемы.")
        expected = schema_for_revision(versions[0][0])
        if (LATEST_TABLES - expected.keys()) & tables:
            raise ValueError("Служебные таблицы не соответствуют записанной ревизии схемы.")
    else:
        if (LATEST_TABLES - initial.keys()) & tables:
            raise ValueError("Служебные таблицы новой схемы найдены без ревизии Alembic.")
        expected = {table: columns for table, columns in initial.items() if table in tables}
        expected["clients"] = {"chat_id", "name"}
    missing = (expected.keys() | set(extra_required_tables)) - tables
    if missing:
        raise ValueError("В резервной копии отсутствуют таблицы: " + ", ".join(sorted(missing)))
    for table, columns in expected.items():
        # All table names above come from this trusted schema contract.
        actual = {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}
        known_columns = initial[table] if legacy else columns
        if (latest[table] - known_columns) & actual:
            raise ValueError(f"Поля таблицы {table} не соответствуют ревизии схемы.")
        absent = columns - actual
        if absent:
            raise ValueError(f"В таблице {table} отсутствуют поля: " + ", ".join(sorted(absent)))
