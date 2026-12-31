"""Durable recovery of individual appointment rescheduling."""

from alembic import op
import sqlalchemy as sa

revision = "0005_pending_reschedules"
down_revision = "0004_user_blocks"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pending_reschedules",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("payload", sa.Text(), nullable=False),
    )


def downgrade():
    # Dropping an active journal could lose the only record of a partial move.
    if op.get_bind().execute(sa.text("SELECT 1 FROM pending_reschedules LIMIT 1")).first():
        raise RuntimeError("Finish pending reschedules before downgrading.")
    op.drop_table("pending_reschedules")
