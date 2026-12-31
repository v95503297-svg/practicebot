"""Persistent user access restrictions, independent of client profiles."""

from alembic import op
import sqlalchemy as sa

revision = "0004_user_blocks"
down_revision = "0003_recurring_booking_skips"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "blocked_users",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("blocked_by", sa.BigInteger(), nullable=False),
        sa.Column("blocked_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("blocked_users")
