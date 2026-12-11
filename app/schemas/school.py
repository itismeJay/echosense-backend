from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _normalize_name(value: str) -> str:
    normalized = " ".join(value.strip().split())
    if not normalized:
        raise ValueError("name must not be blank")
    return normalized


class SchoolCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        return _normalize_name(value)


class SchoolUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_name(value)

    @model_validator(mode="after")
    def require_change(self):
        if not self.model_fields_set:
            raise ValueError("at least one school field must be provided")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class SchoolResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    is_active: bool
    join_code: str
    created_at: datetime
    updated_at: datetime


class JoinCodeResponse(BaseModel):
    school_id: UUID
    join_code: str


class SchoolUserCounts(BaseModel):
    admin: int = 0
    counselor: int = 0
    staff: int = 0


class SchoolSummary(BaseModel):
    """One card on the super admin's All schools page."""

    id: UUID
    name: str
    is_active: bool
    created_at: datetime
    alerts_needing_review: int
    high_today: int
    alerts_this_week: int
    devices_online: int
    devices_total: int
    users: SchoolUserCounts
