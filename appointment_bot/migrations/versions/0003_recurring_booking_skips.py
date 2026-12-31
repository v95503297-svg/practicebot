"""Хранение намеренно отменённых дат регулярных правил."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0003_recurring_booking_skips"
down_revision: Union[str, Sequence[str], None] = "0002_persistent_broadcasts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "recurring_booking_skips",
        sa.Column("subscription_id", sa.Integer(), nullable=False),
        sa.Column("target_date", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("subscription_id", "target_date"),
    )


def downgrade() -> None:
    op.drop_table("recurring_booking_skips")
