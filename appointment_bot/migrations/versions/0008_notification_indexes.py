"""Keep recipient FIFO checks independent of delivered notification history."""

from alembic import op

revision = "0008_notification_indexes"
down_revision = "0007_waitlist"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_notification_outbox_recipient_status", "notification_outbox",
        ["recipient_id", "status"],
    )


def downgrade():
    # This changes only the access path; payloads, leases and dedupe remain.
    op.drop_index("ix_notification_outbox_recipient_status", table_name="notification_outbox")
