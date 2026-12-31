"""Versioned local no-show exceptions; Calendar is never modified."""

from alembic import op
import sqlalchemy as sa


revision = "0014_session_attendance"
down_revision = "0013_therapist_digests"
branch_labels = None
depends_on = None


def _begin_sqlite_transaction():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade():
    _begin_sqlite_transaction()
    op.create_table(
        "session_attendance",
        sa.Column("calendar_key", sa.String(1024), primary_key=True),
        sa.Column("event_id", sa.String(1024), primary_key=True),
        sa.Column("start_iso", sa.String(40), nullable=False),
        sa.Column("end_iso", sa.String(40), nullable=False),
        sa.Column("identity", sa.String(64), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=True),
        sa.Column("no_show", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("marked_by", sa.BigInteger(), nullable=False),
        sa.Column("marked_at", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("no_show IN (0, 1)", name="ck_session_attendance_no_show"),
        sa.CheckConstraint("marked_by > 0", name="ck_session_attendance_marked_by"),
        sa.CheckConstraint("marked_at >= 0", name="ck_session_attendance_marked_at"),
        sa.CheckConstraint("chat_id IS NULL OR chat_id > 0", name="ck_session_attendance_chat_id"),
        sa.CheckConstraint("start_iso < end_iso", name="ck_session_attendance_interval"),
        sa.CheckConstraint("length(identity) = 64", name="ck_session_attendance_identity"),
        sa.CheckConstraint("length(version) = 32", name="ck_session_attendance_version"),
    )
    op.create_index("ix_session_attendance_client", "session_attendance", ["chat_id"])


def downgrade():
    _begin_sqlite_transaction()
    # Tombstones carry concurrency history too: do not erase them silently.
    if op.get_bind().execute(sa.text("SELECT 1 FROM session_attendance LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while session attendance records exist.")
    op.drop_table("session_attendance")
