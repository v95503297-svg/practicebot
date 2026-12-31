"""Shared therapy goals and explicitly opt-in reminders."""

from alembic import op
import sqlalchemy as sa

revision = "0024_therapy_goals"
down_revision = "0023_next_booking_reminders"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("therapy_goals",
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
        sa.CheckConstraint("created_role IN ('client', 'therapist')", name="ck_therapy_goal_author"))
    op.create_index("ix_therapy_goals_client", "therapy_goals", ["chat_id", "created_at", "goal_id"])
    op.create_table("goal_reminder_preferences",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("weekdays_mask", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("minute", sa.Integer(), nullable=False, server_default="660"),
        sa.Column("timezone_name", sa.String(64), nullable=False),
        sa.Column("next_due_at", sa.BigInteger(), nullable=True),
        sa.Column("last_local_date", sa.String(10), nullable=True),
        sa.CheckConstraint("weekdays_mask BETWEEN 0 AND 127", name="ck_goal_reminder_days"),
        sa.CheckConstraint("minute BETWEEN 0 AND 1439", name="ck_goal_reminder_minute"))
    op.create_index("ix_goal_reminder_due", "goal_reminder_preferences", ["next_due_at"])


def downgrade():
    connection = op.get_bind()
    if any(connection.execute(sa.text(query)).first() for query in (
        "SELECT 1 FROM therapy_goals LIMIT 1",
        "SELECT 1 FROM goal_reminder_preferences LIMIT 1",
        "SELECT 1 FROM notification_outbox WHERE kind = 'therapy_goals' LIMIT 1",
    )):
        raise RuntimeError("Cannot discard therapy goals, preferences or notifications.")
    op.drop_table("goal_reminder_preferences")
    op.drop_table("therapy_goals")
