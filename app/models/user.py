from sqlalchemy import Boolean, Column, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, nullable=False, index=True)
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
    notify_low = Column(Boolean, nullable=False, default=False, server_default="false")
    notify_medium = Column(Boolean, nullable=False, default=True, server_default="true")
    notify_high = Column(Boolean, nullable=False, default=True, server_default="true")

    school = relationship("School", back_populates="users", lazy="joined")
