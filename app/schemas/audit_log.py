from datetime import datetime, timezone
from typing import Any, Dict, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)

from app.services.audit import sanitise_metadata


class AuditLogOut(BaseModel):
    id: str
    done_at: Optional[datetime] = None
    done_by_user_id: Optional[str] = None
    done_by_email: Optional[str] = None
    # The actor's current name, looked up when the page is read (not stored in the log).
    done_by_full_name: Optional[str] = None
    done_by_role: Optional[str] = None
    action_done: str
    affected_item_type: str
    affected_item_id: Optional[str] = None
    affected_item_name: Optional[str] = None
    result: Optional[str] = None
    details: Optional[str] = None
    ip_address: Optional[str] = None
    browser_or_app: Optional[str] = None
    request_id: Optional[str] = None
    extra_details: Dict[str, Any] = Field(default_factory=dict)
    saved_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)

    @field_validator("id", "done_by_user_id", mode="before")
    @classmethod
    def stringify_identifiers(cls, value):
        return None if value is None else str(value)

    @field_validator("extra_details", mode="before")
    @classmethod
    def protect_metadata(cls, value):
        return sanitise_metadata(value if isinstance(value, dict) else {})

    @field_serializer("done_at", "saved_at")
    def serialise_utc_datetime(self, value: Optional[datetime]):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class AuditLogPage(BaseModel):
    items: list[AuditLogOut]
    page: int
    page_size: int
    total: int
    total_pages: int
