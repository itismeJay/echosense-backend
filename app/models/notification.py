from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, String, func

from app.database import Base


class Notification(Base):
    """One in-app notification for one user (migration 0029)."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(
            "severity IS NULL OR severity IN ('low', 'medium', 'high')",
            name="ck_notifications_severity",
        ),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    type = Column(String(50), nullable=False)
    title = Column(String(200), nullable=False)
    body = Column(String(1000), nullable=False, default="", server_default="")
    link = Column(String(500), nullable=True)
    alert_id = Column(Integer, ForeignKey("alerts.id", ondelete="SET NULL"), nullable=True)
    # Copied from the alert when the row is created (migration 0030): lowercase
    # low/medium/high, and the alert's action_needed. NULL for non-alert rows.
    severity = Column(String(10), nullable=True)
    action_needed = Column(Boolean, nullable=True)
    is_read = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    read_at = Column(DateTime(timezone=True), nullable=True)
