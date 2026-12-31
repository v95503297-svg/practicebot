"""Retain recurring cancellation and replacement intent across process restarts."""

from alembic import op
import sqlalchemy as sa


revision = "0019_recurring_operations"
down_revision = "0018_query_indexes"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pending_recurring_operations",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.CheckConstraint("kind IN ('cancellation', 'replacement')", name="ck_pending_recurring_kind"),
    )


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM pending_recurring_operations LIMIT 1")).first():
        raise RuntimeError("Wait for recurring operations to finish before downgrading.")
    op.drop_table("pending_recurring_operations")
