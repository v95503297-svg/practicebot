"""Independent between-session practices and opt-in reminders."""

from alembic import op
import sqlalchemy as sa

revision = "0025_therapy_practices"
down_revision = "0024_therapy_goals"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("therapy_practices",
        sa.Column("goal_id", sa.String(32), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("title", sa.String(80), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("created_role", sa.String(16), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("created_role IN ('client', 'therapist')", name="ck_therapy_practice_author"))
    op.create_index("ix_therapy_practices_client", "therapy_practices", ["chat_id", "created_at", "goal_id"])
    op.create_table("practice_reminder_preferences",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("weekdays_mask", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("minute", sa.Integer(), nullable=False, server_default="660"),
        sa.Column("timezone_name", sa.String(64), nullable=False),
        sa.Column("next_due_at", sa.BigInteger(), nullable=True),
        sa.Column("last_local_date", sa.String(10), nullable=True),
        sa.CheckConstraint("weekdays_mask BETWEEN 0 AND 127", name="ck_practice_reminder_days"),
        sa.CheckConstraint("minute BETWEEN 0 AND 1439", name="ck_practice_reminder_minute"))
    op.create_index("ix_practice_reminder_due", "practice_reminder_preferences", ["next_due_at"])


def downgrade():
    connection = op.get_bind()
    if any(connection.execute(sa.text(query)).first() for query in (
        "SELECT 1 FROM therapy_practices LIMIT 1",
        "SELECT 1 FROM practice_reminder_preferences LIMIT 1",
        "SELECT 1 FROM notification_outbox WHERE kind = 'therapy_practices' LIMIT 1",
    )):
        raise RuntimeError("Cannot discard practices, preferences or notifications.")
    op.drop_table("practice_reminder_preferences")
    op.drop_table("therapy_practices")
