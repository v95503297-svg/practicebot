"""Создание текущей схемы и принятие существующей базы под управление."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0001_initial"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _require_columns(table_name: str, required_columns: set[str]) -> None:
    inspector = sa.inspect(op.get_bind())
    existing_columns = {
        column["name"] for column in inspector.get_columns(table_name)
    }
    missing_columns = required_columns - existing_columns
    if missing_columns:
        missing = ", ".join(sorted(missing_columns))
        raise RuntimeError(
            f"Существующая таблица {table_name} несовместима: отсутствуют поля {missing}."
        )


def _ensure_client_columns() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {
        column["name"] for column in inspector.get_columns("clients")
    }
    _require_columns("clients", {"chat_id", "name"})
    if "telegram_contact" not in columns:
        op.add_column("clients", sa.Column("telegram_contact", sa.String(), nullable=True))
    if "reminder_hours" not in columns:
        op.add_column("clients", sa.Column("reminder_hours", sa.Integer(), nullable=True))


def _ensure_recurring_indexes() -> None:
    index_names = {
        index["name"]
        for index in sa.inspect(op.get_bind()).get_indexes("recurring_bookings")
    }
    if "uq_recurring_bookings_chat_id" not in index_names:
        op.create_index(
            "uq_recurring_bookings_chat_id",
            "recurring_bookings",
            ["chat_id"],
            unique=True,
        )


def upgrade() -> None:
    table_names = set(sa.inspect(op.get_bind()).get_table_names())

    if "clients" not in table_names:
        op.create_table(
            "clients",
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("telegram_contact", sa.String(), nullable=True),
            sa.Column("reminder_hours", sa.Integer(), nullable=True),
            sa.PrimaryKeyConstraint("chat_id"),
        )
    else:
        _ensure_client_columns()

    if "recurring_bookings" not in table_names:
        op.create_table(
            "recurring_bookings",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("day_of_week", sa.Integer(), nullable=False),
            sa.Column("time", sa.String(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
    else:
        _require_columns(
            "recurring_bookings",
            {"id", "chat_id", "day_of_week", "time"},
        )
    _ensure_recurring_indexes()

    if "sent_reminders" not in table_names:
        op.create_table(
            "sent_reminders",
            sa.Column("event_id", sa.String(), nullable=False),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("reminder_hours", sa.Integer(), nullable=False),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("event_id", "chat_id", "reminder_hours"),
        )
    else:
        _require_columns(
            "sent_reminders",
            {"event_id", "chat_id", "reminder_hours", "sent_at"},
        )

    if "recurring_booking_notices" not in table_names:
        op.create_table(
            "recurring_booking_notices",
            sa.Column("subscription_id", sa.Integer(), nullable=False),
            sa.Column("target_date", sa.String(), nullable=False),
            sa.Column("reason", sa.String(), nullable=False),
            sa.Column("notified_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("subscription_id", "target_date"),
        )
    else:
        _require_columns(
            "recurring_booking_notices",
            {"subscription_id", "target_date", "reason", "notified_at"},
        )


def downgrade() -> None:
    table_names = set(sa.inspect(op.get_bind()).get_table_names())
    for table_name in (
        "recurring_booking_notices",
        "sent_reminders",
        "recurring_bookings",
        "clients",
    ):
        if table_name in table_names:
            op.drop_table(table_name)
