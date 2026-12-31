"""Durable organizational meeting history, separate from the expiring activity log."""

from alembic import op
import sqlalchemy as sa

revision = "0021_meeting_history"
down_revision = "0020_reminder_occurrences"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("meeting_history_profiles",
                    sa.Column("chat_id", sa.BigInteger(), primary_key=True),
                    sa.Column("legacy_import_allowed", sa.Integer(), nullable=False),
                    sa.Column("created_at", sa.BigInteger(), nullable=False),
                    sa.Column("generation", sa.String(32), nullable=False),
                    sa.Column("revision", sa.Integer(), nullable=False, server_default="0"))
    op.create_table("meeting_records",
                    sa.Column("meeting_id", sa.String(32), primary_key=True),
                    sa.Column("chat_id", sa.BigInteger(), nullable=False),
                    sa.Column("calendar_key", sa.String(1024), nullable=False),
                    sa.Column("event_id", sa.String(2048), nullable=False),
                    sa.Column("start_iso", sa.String(40), nullable=False),
                    sa.Column("end_iso", sa.String(40), nullable=True),
                    sa.Column("identity", sa.String(64), nullable=True),
                    sa.Column("recurring", sa.Integer(), nullable=False),
                    sa.Column("state", sa.String(16), nullable=False),
                    sa.Column("source", sa.String(16), nullable=False),
                    sa.Column("actor", sa.String(16), nullable=False),
                    sa.Column("reason", sa.String(500), nullable=True),
                    sa.Column("created_at", sa.BigInteger(), nullable=False),
                    sa.Column("updated_at", sa.BigInteger(), nullable=False),
                    sa.CheckConstraint("state IN ('pending', 'scheduled', 'cancelled', 'uncertain')", name="ck_meeting_records_state"),
                    sa.CheckConstraint("recurring IN (0, 1)", name="ck_meeting_records_recurring"))
    op.create_index("ix_meeting_records_client_start", "meeting_records", ["chat_id", "start_iso", "meeting_id"])
    op.create_index("ix_meeting_records_occurrence", "meeting_records", ["chat_id", "calendar_key", "event_id", "start_iso"])
    op.create_table("meeting_history_changes",
                    sa.Column("operation_id", sa.String(512), primary_key=True),
                    sa.Column("meeting_id", sa.String(32), nullable=False),
                    sa.Column("chat_id", sa.BigInteger(), nullable=False),
                    sa.Column("action", sa.String(24), nullable=False),
                    sa.Column("phase", sa.String(16), nullable=False),
                    sa.Column("actor", sa.String(16), nullable=False),
                    sa.Column("actor_id", sa.BigInteger(), nullable=True),
                    sa.Column("reason", sa.String(500), nullable=True),
                    sa.Column("payload", sa.Text(), nullable=False),
                    sa.Column("created_at", sa.BigInteger(), nullable=False),
                    sa.Column("confirmed_at", sa.BigInteger(), nullable=True),
                    sa.Column("sequence", sa.Integer(), nullable=False),
                    sa.CheckConstraint("phase IN ('pending', 'applied', 'aborted')", name="ck_meeting_history_changes_phase"))
    op.create_index("ix_meeting_history_changes_meeting", "meeting_history_changes", ["meeting_id", "sequence"])
    op.create_index("ix_meeting_history_changes_client", "meeting_history_changes", ["chat_id"])
    op.create_index("ix_meeting_history_changes_pending", "meeting_history_changes", ["phase", "created_at", "operation_id"])
    op.execute(sa.text("INSERT INTO meeting_history_profiles (chat_id, legacy_import_allowed, created_at, generation) SELECT chat_id, 1, CAST(strftime('%s', 'now') AS INTEGER), lower(hex(randomblob(16))) FROM clients"))


def downgrade():
    for table in ("meeting_records", "meeting_history_changes"):
        if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
            raise RuntimeError("Cannot downgrade while durable meeting history exists.")
    op.drop_table("meeting_history_changes")
    op.drop_table("meeting_records")
    op.drop_table("meeting_history_profiles")
