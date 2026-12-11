import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator


# Deliberately simple: one "@", no whitespace, and a dotted domain. EmailStr is not used
# because email-validator rejects the special-use .local/.test domains used locally.
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s.]+$")
PASSWORD_MIN_LENGTH = 8
# bcrypt only hashes the first 72 bytes and newer releases reject longer input.
PASSWORD_MAX_BYTES = 72


def normalize_email(value: str) -> str:
    return value.strip().lower()


FULL_NAME_MAX_LENGTH = 120


def normalize_full_name(value: str | None) -> str | None:
    """Collapse whitespace; blank means no name."""

    if value is None:
        return None
    normalized = " ".join(value.split())
    if len(normalized) > FULL_NAME_MAX_LENGTH:
        raise ValueError(f"full_name must be at most {FULL_NAME_MAX_LENGTH} characters")
    return normalized or None


def validate_new_password(value: str) -> str:
    if len(value) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"password must be at least {PASSWORD_MIN_LENGTH} characters")
    if len(value.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise ValueError(f"password must be at most {PASSWORD_MAX_BYTES} bytes")
    return value


class LoginRequest(BaseModel):
    email: str
    password: str

    @field_validator("email")
    @classmethod
    def strip_email(cls, value: str) -> str:
        return value.strip()


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    email: str
    full_name: str | None = None
    role: str
    school_id: UUID | None = None
    is_super_admin: bool = False
    must_change_password: bool = False
    email_verified: bool = True
    # "active", or for self-signups "pending_approval" (role "pending") / "rejected".
    account_status: str = "active"
    created_at: datetime | None = None
    # Teachers only: the classrooms whose alerts they see and are pushed. Filled in by
    # the People list and the assignment endpoint; other responses leave it empty.
    classroom_ids: list[UUID] = Field(default_factory=list)

    @field_validator("id", mode="before")
    @classmethod
    def stringify_id(cls, value) -> str:
        return str(value)


class NotificationSettings(BaseModel):
    """The signed-in user's own push settings. notify_high covers HIGH and action_needed."""

    model_config = ConfigDict(from_attributes=True)

    notify_low: bool
    notify_medium: bool
    notify_high: bool


class NotificationSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notify_low: bool | None = None
    notify_medium: bool | None = None
    notify_high: bool | None = None


class TeacherClassroomsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    classroom_ids: list[UUID] = Field(max_length=200)


class PasswordResetResponse(BaseModel):
    """Shown once to the administrator; the person must change it at next sign-in."""

    user: UserOut
    temporary_password: str


class RegisterRequest(BaseModel):
    email: str = Field(max_length=254)
    full_name: str | None = Field(default=None, max_length=500)
    # Ignored: the server generates a temporary password and emails it (migration 0029).
    password: str | None = None
    role: Literal["admin", "staff", "counselor"] = "staff"
    school_id: UUID | None = None
    # Strict: only a JSON true creates a super admin, never "true", 1 or "on".
    is_super_admin: StrictBool = False

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        normalized = normalize_email(value)
        if not EMAIL_PATTERN.fullmatch(normalized):
            raise ValueError("email must be a valid email address")
        return normalized

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, value: str | None) -> str | None:
        return normalize_full_name(value)

    @model_validator(mode="after")
    def validate_super_admin_role(self):
        if self.is_super_admin and self.role != "admin":
            raise ValueError("is_super_admin requires role=admin")
        if self.is_super_admin and self.school_id is not None:
            raise ValueError("a super admin cannot belong to a school")
        return self


class UserUpdate(BaseModel):
    """PATCH /users/{id}: the fields an administrator may edit."""

    model_config = ConfigDict(extra="forbid")

    full_name: str | None = Field(default=None, max_length=500)

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, value: str | None) -> str | None:
        return normalize_full_name(value)

    @model_validator(mode="after")
    def require_change(self):
        if not self.model_fields_set:
            raise ValueError("at least one field must be provided")
        return self


class SignupRequest(BaseModel):
    full_name: str = Field(max_length=500)
    email: str = Field(max_length=254)
    # Checked in the endpoint so a weak one answers 400 WEAK_PASSWORD, like reset-password.
    password: str = Field(max_length=1000)
    school_code: str = Field(max_length=64)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        normalized = normalize_email(value)
        if not EMAIL_PATTERN.fullmatch(normalized):
            raise ValueError("email must be a valid email address")
        return normalized

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, value: str) -> str:
        normalized = normalize_full_name(value)
        if normalized is None:
            raise ValueError("full_name is required")
        return normalized


class ApproveUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # "teacher" is accepted as the dashboard's name for staff.
    role: Literal["staff", "teacher", "counselor"]
    classroom_ids: list[UUID] = Field(default_factory=list, max_length=200)

    @field_validator("role")
    @classmethod
    def teacher_is_staff(cls, value: str) -> str:
        return "staff" if value == "teacher" else value

    @model_validator(mode="after")
    def rooms_only_for_teachers(self):
        if self.role == "counselor" and self.classroom_ids:
            raise ValueError("classroom_ids are only for teachers")
        return self


class RejectUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=300)


class UserCreatedOut(UserOut):
    """A new account; the temporary password is only ever emailed, never returned."""

    welcome_email_status: Literal["sent", "skipped", "failed"]


class VerifyEmailRequest(BaseModel):
    token: str = Field(max_length=200)


class ForgotPasswordRequest(BaseModel):
    email: str = Field(max_length=254)

    @field_validator("email")
    @classmethod
    def strip_email(cls, value: str) -> str:
        return value.strip()


class ResetPasswordRequest(BaseModel):
    token: str = Field(max_length=200)
    # Checked in the endpoint so a weak one answers 400 WEAK_PASSWORD, not 422.
    new_password: str = Field(max_length=1000)


class MessageResponse(BaseModel):
    message: str


class VerifyEmailResponse(MessageResponse):
    # The account's state after verifying: "pending_approval" or "active".
    status: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    must_change_password: bool = False
    user: UserOut


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        return validate_new_password(value)

    @model_validator(mode="after")
    def require_different_password(self):
        if self.new_password == self.current_password:
            raise ValueError("new_password must differ from current_password")
        return self


class PushTokenRequest(BaseModel):
    token: str


class NotificationRecipientAudit(BaseModel):
    controlled_test_mode: bool
    configured_user_reference_present: bool
    configured_recipient_resolved: bool
    selected_recipient_count: int
    eligible_recipient_count: int
    recipient_identifier_masked: str | None
    recipient_internal_id: str | None
    masked_email: str | None
    role: str | None
    account_active_status: Literal["active", "inactive", "not_recorded"]
    has_push_token: bool
    token_structurally_valid: bool
    token_provider: Literal["expo", "unknown", "not_recorded"]
    token_duplicate_count: int
    token_last_updated: Literal["not_recorded"]
    token_stale_status: Literal["not_recorded"]
    selected_recipient_source: Literal["controlled_user", "fallback", "broadcast", "none"]
    broadcast_risk: bool
    failure_reason: str | None = None


class ProviderTestDryRunRequest(BaseModel):
    confirmed_recipient_user_id: int = Field(gt=0)
    physical_device_confirmed: bool


class ProviderTestSendRequest(ProviderTestDryRunRequest):
    test_id: str = Field(min_length=1, max_length=128)
    approve_single_send: bool


class ProviderTestApplicationData(BaseModel):
    type: Literal["provider_test"]
    test_id: str
    route: Literal["/notifications/test"]
    severity: Literal["LOW"]
    is_test: Literal[True]


class ProviderTestPayloadPreview(BaseModel):
    title: Literal["EchoSense notification test"]
    body: Literal[
        "This is a controlled delivery test for the approved device. "
        "No classroom alert was created."
    ]
    priority: Literal["normal"]
    channel_id: Literal["echosense-alerts"] = Field(alias="channelId")
    data: ProviderTestApplicationData


class ProviderTestDryRunResponse(BaseModel):
    test_id: str
    controlled_test_mode: bool
    recipient_internal_id: str
    masked_email: str
    role: str
    account_active_status: Literal["active", "inactive", "not_recorded"]
    token_present: bool
    token_structurally_valid: bool
    token_provider: Literal["expo", "unknown", "not_recorded"]
    token_duplicate_count: int
    recipient_count: Literal[1]
    payload: ProviderTestPayloadPreview
    payload_data_keys: list[str]
    expected_provider_submissions: Literal[1]
    expected_recipients: Literal[1]
    expected_alert_rows: Literal[0]
    expected_event_ids: Literal[0]
    expected_classroom_analytics_writes: Literal[0]


class ProviderTestSendResponse(BaseModel):
    submission_timestamp: datetime
    test_id: str
    masked_recipient: str
    selected_recipient_count: Literal[1]
    provider_http_status: int | None
    provider_classification: Literal[
        "accepted",
        "rejected",
        "invalid_token",
        "rate_limited",
        "temporary_failure",
        "unknown",
    ]
    provider_ticket_id_redacted: str | None
    message_count: Literal[1]
    result_message: str
