"""Alert incident updates.

Revision ID: 20261211_0031
Revises: 20261208_0030

Adds nullable alerts.occurrence_count, alerts.update_reason and alerts.updated_at, and
the alert_updates table that makes POST /alerts/{event_id}/update idempotent on its
Update-Id header. Existing rows are untouched.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261211_0031"
down_revision = "20261208_0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("alerts", sa.Column("occurrence_count", sa.Integer(), nullable=True))
    op.add_column("alerts", sa.Column("update_reason", sa.String(200), nullable=True))
    op.add_column("alerts", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "alert_updates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "alert_id",
            sa.Integer(),
            sa.ForeignKey("alerts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("update_id", sa.String(100), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("alert_id", "update_id", name="uq_alert_updates_alert_id_update_id"),
    )
    op.create_index("ix_alert_updates_alert_id", "alert_updates", ["alert_id"])


def downgrade() -> None:
    op.drop_index("ix_alert_updates_alert_id", table_name="alert_updates")
    op.drop_table("alert_updates")
    op.drop_column("alerts", "updated_at")
    op.drop_column("alerts", "update_reason")
    op.drop_column("alerts", "occurrence_count")
