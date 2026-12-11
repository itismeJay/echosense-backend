import secrets
from uuid import uuid4

from sqlalchemy import Boolean, Column, DateTime, Index, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.database import Base


JOIN_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
JOIN_CODE_LENGTH = 8


def generate_join_code() -> str:
    return "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(JOIN_CODE_LENGTH))


def normalize_join_code(value: str) -> str:
    return "".join(value.split()).replace("-", "").upper()


class School(Base):
    __tablename__ = "schools"
    __table_args__ = (
        Index(
            "uq_schools_normalized_name",
            text("lower(btrim(name))"),
            unique=True,
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name = Column(String(200), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    # Migration 0032. Shared with staff so they can sign up; school admins regenerate it.
    join_code = Column(
        String(16),
        nullable=False,
        unique=True,
        default=generate_join_code,
        server_default=text("upper(substr(md5(random()::text || clock_timestamp()::text), 1, 8))"),
    )
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    classrooms = relationship("Classroom", back_populates="school", lazy="selectin")
    users = relationship("User", back_populates="school")
