"""Add a second optional reminder without changing existing preferences."""

from alembic import op
import sqlalchemy as sa


revision = "0015_second_reminder"
down_revision = "0014_session_attendance"
branch_labels = None
depends_on = None


def _begin_sqlite_transaction():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade():
    _begin_sqlite_transaction()
    op.add_column("clients", sa.Column("second_reminder_hours", sa.Integer(), nullable=True))


def downgrade():
    _begin_sqlite_transaction()
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM clients WHERE second_reminder_hours IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError("Cannot downgrade while second reminder preferences exist.")
    with op.batch_alter_table("clients") as batch:
        batch.drop_column("second_reminder_hours")
