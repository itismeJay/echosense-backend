"""Store the edge's action_needed flag and who acknowledged an alert.

Revision ID: 20261202_0025
Revises: 20261125_0024

alerts.action_needed (default false) and alerts.action_needed_reason mark an alert the
edge says needs prompt action (threat, self-harm, repeated HIGH). alerts.acknowledged_by_user_id
and alerts.acknowledged_at record who first marked the alert reviewed/resolved, and when.
Existing alerts get false / NULL. Downgrade drops the columns.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261202_0025"
down_revision = "20261125_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "alerts",
        sa.Column("action_needed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("alerts", sa.Column("action_needed_reason", sa.String(200), nullable=True))
    op.create_index("ix_alerts_action_needed", "alerts", ["action_needed"])
    op.add_column(
        "alerts",
        sa.Column(
            "acknowledged_by_user_id",
            sa.Integer(),
            sa.ForeignKey(
                "users.id", ondelete="SET NULL", name="fk_alerts_acknowledged_by_user_id"
            ),
            nullable=True,
        ),
    )
    op.add_column("alerts", sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("alerts", "acknowledged_at")
    op.drop_constraint("fk_alerts_acknowledged_by_user_id", "alerts", type_="foreignkey")
    op.drop_column("alerts", "acknowledged_by_user_id")
    op.drop_index("ix_alerts_action_needed", table_name="alerts")
    op.drop_column("alerts", "action_needed_reason")
    op.drop_column("alerts", "action_needed")
