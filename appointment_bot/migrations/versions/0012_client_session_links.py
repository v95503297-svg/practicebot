"""Private client video invitations and durable first-booking state."""

import time

from alembic import op
import sqlalchemy as sa


revision = "0012_client_session_links"
down_revision = "0011_therapist_workspace"
branch_labels = None
depends_on = None


def _begin_sqlite_transaction():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade():
    _begin_sqlite_transaction()
    op.create_table(
        "client_session_links",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("url", sa.String(512), nullable=True),
        sa.Column("session_key", sa.String(24), nullable=True, unique=True),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "client_booking_state",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("first_operation", sa.String(64), nullable=True),
        sa.Column("setup_token", sa.String(32), nullable=True, unique=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )
    # No reliable lifetime history exists for legacy profiles. Never tell the
    # therapist that an established client's next appointment is their first.
    op.get_bind().execute(sa.text(
        "INSERT INTO client_booking_state (chat_id, created_at) SELECT chat_id, :now FROM clients"
    ), {"now": int(time.time())})


def downgrade():
    _begin_sqlite_transaction()
    for table in ("client_session_links", "client_booking_state"):
        if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} LIMIT 1")).first():
            raise RuntimeError("Cannot downgrade while client session link or booking state exists.")
    op.drop_table("client_booking_state")
    op.drop_table("client_session_links")
