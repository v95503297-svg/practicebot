"""Versioned organizational archive, independent of bookings and access blocks."""

from alembic import op
import sqlalchemy as sa


revision = "0016_client_archives"
down_revision = "0015_second_reminder"
branch_labels = None
depends_on = None


def _begin_sqlite_transaction():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade():
    _begin_sqlite_transaction()
    op.create_table(
        "client_archives",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("archived", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("chat_id > 0", name="ck_client_archives_chat_id"),
        sa.CheckConstraint("archived IN (0, 1)", name="ck_client_archives_archived"),
        sa.CheckConstraint("length(version) = 32", name="ck_client_archives_version"),
        sa.CheckConstraint("updated_at >= 0", name="ck_client_archives_updated_at"),
        sa.CheckConstraint("updated_by > 0", name="ck_client_archives_updated_by"),
    )


def downgrade():
    _begin_sqlite_transaction()
    if op.get_bind().execute(sa.text("SELECT 1 FROM client_archives LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while client archive records exist.")
    op.drop_table("client_archives")
