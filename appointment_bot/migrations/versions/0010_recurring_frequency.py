"""Support one/two weekly appointments and anchored fortnightly appointments."""

from alembic import op
import sqlalchemy as sa


revision = "0010_recurring_frequency"
down_revision = "0009_recurring_pauses"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("recurring_bookings", sa.Column(
        "interval_weeks", sa.Integer(), nullable=False, server_default="1",
    ))
    op.add_column("recurring_bookings", sa.Column("anchor_date", sa.String(10), nullable=True))
    op.add_column("recurring_bookings", sa.Column("second_day_of_week", sa.Integer(), nullable=True))
    op.add_column("recurring_bookings", sa.Column("second_time", sa.String(), nullable=True))


def downgrade():
    # Losing phase or the second slot could reserve a wrong date or silently
    # reopen a promised slot. Never convert active extended rules on rollback.
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM recurring_bookings WHERE interval_weeks != 1 "
        "OR anchor_date IS NOT NULL OR second_day_of_week IS NOT NULL "
        "OR second_time IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError("Cannot downgrade while extended recurring schedules exist.")
    with op.batch_alter_table("recurring_bookings") as batch:
        batch.drop_column("second_time")
        batch.drop_column("second_day_of_week")
        batch.drop_column("anchor_date")
        batch.drop_column("interval_weeks")
