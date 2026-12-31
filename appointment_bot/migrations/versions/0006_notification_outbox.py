"""Durable business notification delivery and deduplication ledger."""

from alembic import op
import sqlalchemy as sa

revision = "0006_notification_outbox"
down_revision = "0005_pending_reschedules"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "notification_outbox",
        sa.Column("key", sa.String(512), primary_key=True),
        sa.Column("recipient_id", sa.BigInteger(), nullable=False),
        sa.Column("subject_id", sa.BigInteger(), nullable=True),
        sa.Column("recipient_is_client", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(48), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("markup_json", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("due_at", sa.BigInteger(), nullable=False),
        sa.Column("lease_until", sa.BigInteger(), nullable=True),
        sa.Column("lease_token", sa.String(32), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("error_category", sa.String(32), nullable=True),
    )
    op.create_index("ix_notification_outbox_due", "notification_outbox", ["status", "due_at"])
    op.create_index("ix_notification_outbox_subject", "notification_outbox", ["subject_id"])
    op.create_index("ix_notification_outbox_recipient", "notification_outbox", ["recipient_id"])


def downgrade():
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM notification_outbox WHERE status IN ('pending', 'sending') LIMIT 1"
    )).first():
        raise RuntimeError("Finish pending notifications before downgrading.")
    op.drop_table("notification_outbox")
