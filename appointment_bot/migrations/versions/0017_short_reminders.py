"""Support 15-minute reminders and enable the first reminder once for all clients."""

from alembic import op
import sqlalchemy as sa


revision = "0017_short_reminders"
down_revision = "0016_client_archives"
branch_labels = None
depends_on = None


def _begin_and_require_settled_reschedules():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    # An administrator's durable authorization includes the original reminder
    # preference. Finish recovery before changing those profile snapshots.
    if connection.execute(sa.text("SELECT 1 FROM pending_reschedules LIMIT 1")).first():
        raise RuntimeError("Cannot migrate reminders while pending reschedules exist.")


def upgrade():
    _begin_and_require_settled_reschedules()
    with op.batch_alter_table("clients") as batch:
        batch.alter_column(
            "reminder_hours", existing_type=sa.Integer(), type_=sa.Float(),
            existing_nullable=True, server_default=sa.text("0.25"),
        )
        batch.alter_column(
            "second_reminder_hours", existing_type=sa.Integer(), type_=sa.Float(),
            existing_nullable=True,
        )
    with op.batch_alter_table("sent_reminders") as batch:
        batch.alter_column(
            "reminder_hours", existing_type=sa.Integer(), type_=sa.Float(),
            existing_nullable=False,
        )
    # This policy applies exactly once; later opt-outs remain NULL on restart.
    op.execute(sa.text("UPDATE clients SET reminder_hours = 0.25"))


def downgrade():
    _begin_and_require_settled_reschedules()
    connection = op.get_bind()
    for table, column in (
        ("clients", "reminder_hours"),
        ("clients", "second_reminder_hours"),
        ("sent_reminders", "reminder_hours"),
    ):
        if connection.execute(sa.text(
            f"SELECT 1 FROM {table} WHERE {column} != CAST({column} AS INTEGER) LIMIT 1"
        )).first():
            raise RuntimeError("Cannot downgrade while fractional reminder preferences or receipts exist.")
    with op.batch_alter_table("clients") as batch:
        batch.alter_column(
            "reminder_hours", existing_type=sa.Float(), type_=sa.Integer(),
            existing_nullable=True, server_default=None,
        )
        batch.alter_column(
            "second_reminder_hours", existing_type=sa.Float(), type_=sa.Integer(),
            existing_nullable=True,
        )
    with op.batch_alter_table("sent_reminders") as batch:
        batch.alter_column(
            "reminder_hours", existing_type=sa.Float(), type_=sa.Integer(),
            existing_nullable=False,
        )
