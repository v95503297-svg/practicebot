"""Therapist absences and minimal appointment lifecycle history."""

from alembic import op
import sqlalchemy as sa


revision = "0011_therapist_workspace"
down_revision = "0010_recurring_frequency"
branch_labels = None
depends_on = None


def _begin_sqlite_transaction():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        # SQLite's legacy driver does not BEGIN for DDL, even while SQLAlchemy
        # reports a logical transaction. Keep the tables/indexes and Alembic's
        # subsequent version update in one transaction, committed by Alembic.
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade():
    _begin_sqlite_transaction()
    op.create_table(
        "therapist_absences",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("from_on", sa.String(10), nullable=False),
        sa.Column("through_on", sa.String(10), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_therapist_absences_dates", "therapist_absences", ["from_on", "through_on"])
    op.create_table(
        "appointment_activity",
        sa.Column("key", sa.String(512), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("event_id", sa.String(255), nullable=True),
        sa.Column("old_start", sa.String(64), nullable=True),
        sa.Column("new_start", sa.String(64), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_appointment_activity_client_created", "appointment_activity", ["chat_id", "created_at"])


def downgrade():
    _begin_sqlite_transaction()
    # Removing periods would silently reopen promised time; dropping activity
    # would destroy retained history. Only an empty feature can be downgraded.
    for table in ("therapist_absences", "appointment_activity"):
        if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
            raise RuntimeError("Cannot downgrade while therapist workspace data exists.")
    op.drop_index("ix_appointment_activity_client_created", table_name="appointment_activity")
    op.drop_table("appointment_activity")
    op.drop_index("ix_therapist_absences_dates", table_name="therapist_absences")
    op.drop_table("therapist_absences")
