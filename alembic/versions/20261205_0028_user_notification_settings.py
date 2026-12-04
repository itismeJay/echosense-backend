"""Per-user notification settings.

Revision ID: 20261205_0028
Revises: 20261204_0027

Adds users.notify_low (default false), notify_medium (default true) and notify_high
(default true; covers HIGH and action_needed). Existing users get their role's defaults:
counselors medium off; admins all off. These
replace school_settings.push_levels for deciding who is pushed; that column is kept
(unused) so a downgrade loses nothing. Downgrade drops the three columns.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261205_0028"
down_revision = "20261204_0027"
branch_labels = None
depends_on = None

COLUMNS = (("notify_low", "false"), ("notify_medium", "true"), ("notify_high", "true"))


def upgrade() -> None:
    for name, default in COLUMNS:
        op.add_column(
            "users",
            sa.Column(name, sa.Boolean(), nullable=False, server_default=sa.text(default)),
        )
    # The columns are new, so this only sets role defaults, never a user's own choice.
    op.execute("UPDATE users SET notify_medium = false WHERE role = 'counselor'")
    op.execute("UPDATE users SET notify_medium = false, notify_high = false WHERE role = 'admin'")


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_column("users", name)
