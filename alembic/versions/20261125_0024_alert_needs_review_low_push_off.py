"""Store needs_review on alerts and turn LOW push back off by default.

Revision ID: 20261125_0024
Revises: 20261113_0023

alerts.needs_review marks a possible but uncertain detection: shown on the dashboard for
review, never pushed. Existing alerts get false.

school_settings.push_levels defaults to HIGH, MEDIUM again (undoing 0022's default).
Schools exactly on the 0022 default (HIGH, MEDIUM, LOW) go back to HIGH, MEDIUM unless an
administrator ever changed push levels themselves (an audited UPDATE_SCHOOL_SETTINGS whose
changed_fields include push_levels); those schools keep their choice. Idempotent. The audit
log is only read. Downgrade drops the column and restores 0022's default the same way.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261125_0024"
down_revision = "20261113_0023"
branch_labels = None
depends_on = None

WITHOUT_LOW = "ARRAY['HIGH', 'MEDIUM']::varchar[]"
WITH_LOW = "ARRAY['HIGH', 'MEDIUM', 'LOW']::varchar[]"

ADMIN_CHOSE_PUSH_LEVELS = """
NOT EXISTS (
    SELECT 1 FROM audit_logs a
    WHERE a.school_id = school_settings.school_id
      AND a.action = 'UPDATE_SCHOOL_SETTINGS'
      AND (a.metadata -> 'changed_fields') ? 'push_levels'
)
"""


def upgrade() -> None:
    op.add_column(
        "alerts",
        sa.Column("needs_review", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_alerts_needs_review", "alerts", ["needs_review"])

    op.alter_column("school_settings", "push_levels", server_default=sa.text(WITHOUT_LOW))
    op.execute(
        f"UPDATE school_settings SET push_levels = {WITHOUT_LOW} "
        f"WHERE push_levels = {WITH_LOW} AND {ADMIN_CHOSE_PUSH_LEVELS}"
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE school_settings SET push_levels = {WITH_LOW} "
        f"WHERE push_levels = {WITHOUT_LOW} AND {ADMIN_CHOSE_PUSH_LEVELS}"
    )
    op.alter_column("school_settings", "push_levels", server_default=sa.text(WITH_LOW))

    op.drop_index("ix_alerts_needs_review", table_name="alerts")
    op.drop_column("alerts", "needs_review")
