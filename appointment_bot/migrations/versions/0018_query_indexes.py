"""Bound client cleanup and retention work independently of ledger history."""

from alembic import op


revision = "0018_query_indexes"
down_revision = "0017_short_reminders"
branch_labels = None
depends_on = None


INDEXES = (
    ("ix_sent_reminders_client", "sent_reminders", ["chat_id"]),
    ("ix_broadcast_recipients_client", "broadcast_recipients", ["chat_id"]),
    ("ix_appointment_activity_created", "appointment_activity", ["created_at"]),
)


def upgrade():
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns, unique=False)


def downgrade():
    # Only access paths change; rows, dedupe keys and versions are preserved.
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
