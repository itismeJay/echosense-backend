"""Notification severity and action_needed.

Revision ID: 20261208_0030
Revises: 20261207_0029

Adds nullable notifications.severity (low/medium/high) and notifications.action_needed,
copied from the linked alert. Existing rows are backfilled from their alert only where
still NULL (idempotent); rows without an alert stay NULL.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261208_0030"
down_revision = "20261207_0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notifications", sa.Column("severity", sa.String(10), nullable=True))
    op.add_column("notifications", sa.Column("action_needed", sa.Boolean(), nullable=True))
    op.create_check_constraint(
        "ck_notifications_severity",
        "notifications",
        "severity IS NULL OR severity IN ('low', 'medium', 'high')",
    )
    op.execute(
        """
        UPDATE notifications AS n
        SET severity = lower(a.severity), action_needed = a.action_needed
        FROM alerts AS a
        WHERE n.alert_id = a.id AND n.severity IS NULL AND n.action_needed IS NULL
        """
    )


def downgrade() -> None:
    op.drop_constraint("ck_notifications_severity", "notifications", type_="check")
    op.drop_column("notifications", "action_needed")
    op.drop_column("notifications", "severity")
