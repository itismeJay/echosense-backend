from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from app.database import Base


class AuditLog(Base):
    """One row per recorded action: who did what, to which item, and when.

    The table is append-only (database triggers reject UPDATE/DELETE/TRUNCATE).
    """

    __tablename__ = "activity_log"
    __table_args__ = (
        CheckConstraint(
            "result IS NULL OR result IN ('SUCCESS', 'FAILURE')",
            name="ck_activity_log_result",
        ),
        Index("ix_activity_log_done_at", "done_at"),
        Index("ix_activity_log_done_by_user_id", "done_by_user_id"),
        Index("ix_activity_log_done_by_email", "done_by_email"),
        Index("ix_activity_log_action_done", "action_done"),
        Index("ix_activity_log_affected_item_type", "affected_item_type"),
        Index("ix_activity_log_result", "result"),
        Index("ix_activity_log_school_id", "school_id"),
    )

    # Keep the existing database primary-key column so legacy rows retain IDs.
    id = Column("log_id", Integer, primary_key=True)
    done_at = Column(
        DateTime(timezone=True),
        nullable=True,
        server_default=func.now(),
    )
    done_by_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL", name="fk_activity_log_done_by_user_id_users"),
        nullable=True,
    )
    done_by_email = Column(String(320), nullable=True)
    done_by_role = Column(String(50), nullable=True)
    school_id = Column(
        UUID(as_uuid=True),
        ForeignKey("schools.id", ondelete="RESTRICT", name="fk_activity_log_school_id_schools"),
        nullable=True,
    )
    action_done = Column(String(100), nullable=False)
    affected_item_type = Column(String(100), nullable=False)
    affected_item_id = Column(String(100), nullable=True)
    affected_item_name = Column(String(500), nullable=True)
    result = Column(String(10), nullable=True)
    details = Column(String(500), nullable=True)
    ip_address = Column(String(45), nullable=True)
    browser_or_app = Column(String(512), nullable=True)
    request_id = Column(String(36), nullable=True)
    extra_details = Column(
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
        default=dict,
        server_default="{}",
    )
    saved_at = Column(DateTime(timezone=True), nullable=True, server_default=func.now())

    # Retained only so pre-migration rows preserve their original naive value.
    # New audit events never populate this column.
    legacy_performed_at = Column(DateTime, nullable=True)
