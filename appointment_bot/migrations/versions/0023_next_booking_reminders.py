"""Enable next-booking reminders for all profiles, without a historical backlog."""

import time

from alembic import op
import sqlalchemy as sa

revision = "0023_next_booking_reminders"
down_revision = "0022_client_timezones"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("clients", sa.Column("next_booking_hours", sa.Integer(), nullable=True, server_default="24"))
    op.add_column("clients", sa.Column("next_booking_since", sa.BigInteger(), nullable=False, server_default="0"))
    op.get_bind().execute(sa.text("UPDATE clients SET next_booking_since = :now"), {"now": int(time.time())})
    op.create_index("ix_meeting_records_ended", "meeting_records", ["state", "end_iso"])


def downgrade():
    # Empty synthetic databases may roll back; never discard a real preference
    # or let an older sender deliver a message it cannot validate.
    connection = op.get_bind()
    if (connection.execute(sa.text("SELECT 1 FROM clients LIMIT 1")).first()
            or connection.execute(sa.text("SELECT 1 FROM notification_outbox WHERE kind = 'next_booking' LIMIT 1")).first()):
        raise RuntimeError("Cannot downgrade while next-booking reminder preferences or notifications exist.")
    op.drop_index("ix_meeting_records_ended", table_name="meeting_records")
    with op.batch_alter_table("clients") as batch:
        batch.drop_column("next_booking_since")
        batch.drop_column("next_booking_hours")
