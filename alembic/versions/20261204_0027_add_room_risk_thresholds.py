"""Per-school room risk thresholds.

Revision ID: 20261204_0027
Revises: 20261204_0026

Adds school_settings.risk_watch_score and risk_action_score (scores per 7 days; see
docs/room_risk.md). Existing schools get the defaults (10 and 25); nothing else changes.
Downgrade drops the two columns.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261204_0027"
down_revision = "20261204_0026"
branch_labels = None
depends_on = None

CHECK = "ck_school_settings_risk_thresholds"


def upgrade() -> None:
    op.add_column(
        "school_settings",
        sa.Column("risk_watch_score", sa.Integer(), nullable=False, server_default="10"),
    )
    op.add_column(
        "school_settings",
        sa.Column("risk_action_score", sa.Integer(), nullable=False, server_default="25"),
    )
    op.create_check_constraint(
        CHECK,
        "school_settings",
        "risk_watch_score >= 1 AND risk_action_score > risk_watch_score",
    )


def downgrade() -> None:
    op.drop_constraint(CHECK, "school_settings", type_="check")
    op.drop_column("school_settings", "risk_action_score")
    op.drop_column("school_settings", "risk_watch_score")
