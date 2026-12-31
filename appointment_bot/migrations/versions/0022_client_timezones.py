"""Optional manually selected display timezone; existing schedules stay unchanged."""

from alembic import op
import sqlalchemy as sa


revision = "0022_client_timezones"
down_revision = "0021_meeting_history"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("clients", sa.Column("timezone_name", sa.String(64), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM clients WHERE timezone_name IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError("Cannot downgrade while client timezone preferences exist.")
    with op.batch_alter_table("clients") as batch:
        batch.drop_column("timezone_name")
