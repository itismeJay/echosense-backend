from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.database import Base

ACCOUNT_ACTIVE = "active"
ACCOUNT_PENDING = "pending_approval"
ACCOUNT_REJECTED = "rejected"
# The role a self-signup holds until approval: matches no role check or recipient query.
PENDING_ROLE = "pending"

# Each role's notify_* defaults for new accounts; teachers (staff) and unknown roles get
# low off / medium on / high on. Existing users got the same by migration 0028.
ROLE_NOTIFICATION_DEFAULTS = {
    "staff": {"notify_low": False, "notify_medium": True, "notify_high": True},
    "counselor": {"notify_low": False, "notify_medium": False, "notify_high": True},
    "admin": {"notify_low": False, "notify_medium": False, "notify_high": False},
}


def role_notification_defaults(role: str | None) -> dict[str, bool]:
    return dict(ROLE_NOTIFICATION_DEFAULTS.get(role or "", ROLE_NOTIFICATION_DEFAULTS["staff"]))


def _role_default(field: str):
    def default(context) -> bool:
        return role_notification_defaults(context.get_current_parameters().get("role"))[field]

    return default


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, nullable=False, index=True)
    full_name = Column(String(120), nullable=True)
    hashed_password = Column(String, nullable=False)
    role = Column(String, default="staff", nullable=False)
    push_token = Column(String, nullable=True)
    school_id = Column(
        UUID(as_uuid=True),
        ForeignKey("schools.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    is_super_admin = Column(Boolean, nullable=False, default=False, server_default="false")
    must_change_password = Column(Boolean, nullable=False, default=False, server_default="false")
    # Own push settings (migration 0028). notify_high covers HIGH and action_needed.
    # Defaults depend on the role (ROLE_NOTIFICATION_DEFAULTS).
    notify_low = Column(
        Boolean, nullable=False, default=_role_default("notify_low"), server_default="false"
    )
    notify_medium = Column(
        Boolean, nullable=False, default=_role_default("notify_medium"), server_default="true"
    )
    notify_high = Column(
        Boolean, nullable=False, default=_role_default("notify_high"), server_default="true"
    )

    # Migration 0029. Accounts an administrator creates start unverified until the
    # activation link is used; every older account was marked verified.
    email_verified = Column(Boolean, nullable=False, default=True, server_default="true")
    # When the emailed temporary password stops working (cleared on change-password).
    temp_password_expires_at = Column(DateTime(timezone=True), nullable=True)
    # Set by a password reset; access tokens issued before it are refused.
    password_changed_at = Column(DateTime(timezone=True), nullable=True)

    # Migration 0032. Self-signups start 'pending_approval' (role 'pending', no data access)
    # until a school admin approves or rejects them; everyone else is 'active'.
    account_status = Column(
        String(20), nullable=False, default=ACCOUNT_ACTIVE, server_default=ACCOUNT_ACTIVE
    )
    # Null for accounts that existed before migration 0033 (their real date is unknown).
    created_at = Column(DateTime(timezone=True), nullable=True, server_default=func.now())

    school = relationship("School", back_populates="users", lazy="joined")
