"""Opt-in therapist digests, with settings and period deduplication state."""

from alembic import op
import sqlalchemy as sa


revision = "0013_therapist_digests"
down_revision = "0012_client_session_links"
branch_labels = None
depends_on = None


def _begin_sqlite_transaction():
    connection = op.get_bind()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade():
    _begin_sqlite_transaction()
    # Do not create defaults here: the service lazily creates disabled settings
    # when an authorized therapist opens them. Migration never enables delivery.
    op.create_table(
        "therapist_digest_preferences",
        sa.Column("admin_id", sa.BigInteger(), primary_key=True),
        sa.Column("kind", sa.String(24), primary_key=True),
        sa.Column("enabled", sa.Integer(), nullable=False),
        sa.Column("minute", sa.Integer(), nullable=False),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.Column("month_day", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("activated_at", sa.BigInteger(), nullable=False),
        sa.Column("last_period", sa.String(10), nullable=True),
        sa.Column("last_expires_at", sa.BigInteger(), nullable=True),
        sa.CheckConstraint("enabled IN (0, 1)", name="ck_therapist_digest_enabled"),
        sa.CheckConstraint("minute BETWEEN 0 AND 1439", name="ck_therapist_digest_minute"),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_therapist_digest_weekday"),
        sa.CheckConstraint("month_day IN (0, 1)", name="ck_therapist_digest_month_day"),
        sa.CheckConstraint(
            "kind IN ('day', 'week_plan', 'week_result', 'month_result')",
            name="ck_therapist_digest_kind",
        ),
    )


def downgrade():
    _begin_sqlite_transaction()
    if op.get_bind().execute(sa.text("SELECT 1 FROM therapist_digest_preferences LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while therapist digest preferences exist.")
    op.drop_table("therapist_digest_preferences")
