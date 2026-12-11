"""Self-signup: user names, account approval status and school join codes.

Revision ID: 20261211_0032
Revises: 20261211_0031

Adds nullable users.full_name, users.account_status ('active' for every existing user,
'pending_approval' / 'rejected' for self-signups) and schools.join_code. Existing schools
without a code get a random one; codes already set are never overwritten.
"""

import secrets

import sqlalchemy as sa
from alembic import op

revision = "20261211_0032"
down_revision = "20261211_0031"
branch_labels = None
depends_on = None

SERVER_DEFAULT = "upper(substr(md5(random()::text || clock_timestamp()::text), 1, 8))"
JOIN_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def _code() -> str:
    return "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(8))


def upgrade() -> None:
    op.add_column("users", sa.Column("full_name", sa.String(120), nullable=True))
    op.add_column(
        "users",
        sa.Column("account_status", sa.String(20), nullable=False, server_default="active"),
    )
    op.create_check_constraint(
        "ck_users_account_status",
        "users",
        "account_status IN ('active', 'pending_approval', 'rejected')",
    )
    op.add_column("schools", sa.Column("join_code", sa.String(16), nullable=True))
    connection = op.get_bind()
    used = {
        row[0]
        for row in connection.execute(
            sa.text("SELECT join_code FROM schools WHERE join_code IS NOT NULL")
        )
    }
    missing = connection.execute(sa.text("SELECT id FROM schools WHERE join_code IS NULL"))
    for (school_id,) in list(missing):
        code = _code()
        while code in used:
            code = _code()
        used.add(code)
        connection.execute(
            sa.text("UPDATE schools SET join_code = :code WHERE id = :id AND join_code IS NULL"),
            {"code": code, "id": school_id},
        )
    # Fallback for rows inserted outside the app (raw SQL, scripts): 8 hex characters.
    # The app sets its own code from JOIN_CODE_ALPHABET.
    op.alter_column(
        "schools",
        "join_code",
        nullable=False,
        server_default=sa.text(SERVER_DEFAULT),
    )
    op.create_unique_constraint("uq_schools_join_code", "schools", ["join_code"])


def downgrade() -> None:
    op.drop_constraint("uq_schools_join_code", "schools", type_="unique")
    op.drop_column("schools", "join_code")
    op.drop_constraint("ck_users_account_status", "users", type_="check")
    op.drop_column("users", "account_status")
    op.drop_column("users", "full_name")
