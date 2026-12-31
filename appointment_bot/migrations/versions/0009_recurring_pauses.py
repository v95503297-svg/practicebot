"""Persist recurring pauses before releasing confirmed automatic appointments."""

import datetime

from alembic import op
import sqlalchemy as sa

revision = "0009_recurring_pauses"
down_revision = "0008_notification_indexes"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "recurring_pauses",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("rule_id", sa.Integer(), nullable=False),
        sa.Column("rule_day", sa.Integer(), nullable=False),
        sa.Column("rule_time", sa.String(), nullable=False),
        sa.Column("from_on", sa.String(10), nullable=False),
        sa.Column("resume_on", sa.String(10), nullable=False),
        sa.Column("operation", sa.String(32), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )
    op.create_index("ix_recurring_pauses_recovery", "recurring_pauses", ["phase", "resume_on"])


def downgrade():
    # UTC yesterday is conservative for every supported local timezone: a
    # rollback must not silently remove a still-effective booking suppression.
    safe_before = (datetime.datetime.now(datetime.timezone.utc).date()
                   - datetime.timedelta(days=1)).isoformat()
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM recurring_pauses WHERE phase = 'releasing' OR resume_on > :safe_before LIMIT 1"
    ), {"safe_before": safe_before}).first():
        raise RuntimeError("Wait for recurring pauses to expire before downgrading.")
    op.drop_table("recurring_pauses")
