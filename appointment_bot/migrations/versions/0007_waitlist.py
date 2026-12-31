"""Explicit expiring waitlist preferences and typed notification offers."""

import time

from alembic import op
import sqlalchemy as sa

revision = "0007_waitlist"
down_revision = "0006_notification_outbox"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "waitlist_subscriptions",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("weekdays_mask", sa.Integer(), nullable=False),
        sa.Column("start_minute", sa.Integer(), nullable=False),
        sa.Column("end_minute", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("last_alert_at", sa.BigInteger(), nullable=True),
    )
    op.create_index("ix_waitlist_subscriptions_expiry", "waitlist_subscriptions", ["expires_at"])
    op.create_table(
        "waitlist_offers",
        sa.Column("notification_key", sa.String(512), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("start_iso", sa.String(), nullable=False),
        sa.Column("end_iso", sa.String(), nullable=False),
    )
    op.create_index("ix_waitlist_offers_chat", "waitlist_offers", ["chat_id"])


def downgrade():
    connection = op.get_bind()
    active = connection.execute(sa.text(
        "SELECT 1 FROM waitlist_subscriptions WHERE expires_at > :now LIMIT 1"
    ), {"now": int(time.time())}).first()
    pending = connection.execute(sa.text(
        "SELECT 1 FROM notification_outbox WHERE kind = 'waitlist' "
        "AND status IN ('pending', 'sending') LIMIT 1"
    )).first()
    if active or pending:
        raise RuntimeError("Disable active waitlists and finish pending offers before downgrading.")
    op.drop_table("waitlist_offers")
    op.drop_table("waitlist_subscriptions")
