"""users.created_at.

Revision ID: 20261211_0033
Revises: 20261211_0032

Adds nullable users.created_at defaulting to now() for new rows. Existing users keep NULL:
their real creation time is unknown, and backfilling now() would misreport it.
"""

import sqlalchemy as sa
from alembic import op

revision = "20261211_0033"
down_revision = "20261211_0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Add without a default first so existing rows stay NULL, then set the default.
    op.add_column("users", sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column("users", "created_at", server_default=sa.text("now()"))


def downgrade() -> None:
    op.drop_column("users", "created_at")
