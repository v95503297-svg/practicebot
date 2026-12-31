"""Bind reminders to meeting starts without replaying historical receipts."""

from alembic import op
import sqlalchemy as sa


revision = "0020_reminder_occurrences"
down_revision = "0019_recurring_operations"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sent_reminders", sa.Column("occurrence_start", sa.String(40), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM pending_recurring_operations LIMIT 1")).first():
        raise RuntimeError("Wait for recurring operations to finish before downgrading.")
    # Losing bound starts would make an older runtime suppress moved meetings.
    # Never silently discard this recovery/deduplication information.
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM sent_reminders WHERE occurrence_start IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError("Cannot downgrade while occurrence-bound reminders exist.")
    with op.batch_alter_table("sent_reminders") as batch:
        batch.drop_column("occurrence_start")
