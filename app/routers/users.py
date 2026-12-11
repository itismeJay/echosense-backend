from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List
from uuid import UUID
from app.database import get_db
from app.models.school import School
from app.models.user import (
    ACCOUNT_ACTIVE,
    ACCOUNT_PENDING,
    ACCOUNT_REJECTED,
    User,
    role_notification_defaults,
)
from app.schemas.user import (
    ApproveUserRequest,
    RejectUserRequest,
    UserUpdate,
    NotificationRecipientAudit,
    PasswordResetResponse,
    ProviderTestDryRunRequest,
    ProviderTestDryRunResponse,
    ProviderTestSendRequest,
    ProviderTestSendResponse,
    PushTokenRequest,
    RegisterRequest,
    TeacherClassroomsUpdate,
    UserCreatedOut,
    UserOut,
)
from datetime import datetime, timezone

from app.models.user_token import ACTIVATION
from app.routers.auth import (
    AccountAuditAction,
    create_user_account,
    get_current_user,
    pwd_context,
    require_admin,
    send_welcome_email,
)
from app.services.account_tokens import (
    TEMP_PASSWORD_TTL,
    api_error,
    generate_strong_temporary_password,
    issue_token,
    revoke_tokens,
)
from app.services import email as email_service
from app.services.notification_service import NotificationType, notify
from app.services.classroom_teachers import (
    classroom_ids_by_user,
    require_advisers_remain,
    set_teacher_classrooms,
)
from app.services.temporary_password import generate_temporary_password
from app.services.notification_recipients import resolve_notification_recipients
from app.notifications.push import (
    PROVIDER_TEST_DATA_KEYS,
    provider_test_payload_preview,
    submit_expo_provider_test,
)
from app.notifications.tokens import is_structurally_valid_push_token, normalize_push_token
from app.services.provider_test import (
    ProviderTestGateError,
    consume_provider_test_dry_run,
    create_provider_test_dry_run,
)
from app.services.audit import (
    AuditAction,
    AuditResource,
    AuditStatus,
    record_audit_event,
)
from app.services.school_access import is_global_admin, resolve_school_scope

router = APIRouter(prefix="/users", tags=["Users"])
admin_router = APIRouter(prefix="/admin", tags=["Users"])


def _mask_email(email: str | None) -> str | None:
    if not isinstance(email, str) or "@" not in email:
        return None
    local, domain = email.rsplit("@", 1)
    if not local or not domain:
        return None
    if len(local) == 1:
        masked_local = "*"
    elif len(local) == 2:
        masked_local = f"{local[0]}*"
    else:
        masked_local = f"{local[0]}***{local[-1]}"
    return f"{masked_local}@{domain}"


def _diagnostic_school_scope(current_user: User) -> UUID | None:
    """Super admins diagnose every school; school admins only their own recipients."""

    if is_global_admin(current_user):
        return None
    if current_user.school_id is None:
        raise HTTPException(status_code=403, detail="Administrator is not assigned to a school")
    return current_user.school_id


def _recipient_internal_id(user_id: int | None) -> str | None:
    return f"user_id:{user_id}" if user_id is not None else None


def _notification_recipient_audit(selection) -> NotificationRecipientAudit:
    return NotificationRecipientAudit(
        controlled_test_mode=selection.controlled_test_mode,
        configured_user_reference_present=selection.configured_user_reference_present,
        configured_recipient_resolved=selection.configured_recipient_resolved,
        selected_recipient_count=selection.selected_recipient_count,
        eligible_recipient_count=selection.eligible_recipient_count,
        recipient_identifier_masked=selection.recipient_identifier_masked,
        recipient_internal_id=_recipient_internal_id(selection.recipient_user_id),
        masked_email=_mask_email(selection.recipient_email),
        role=selection.recipient_role,
        account_active_status=selection.account_active_status,
        has_push_token=selection.has_push_token,
        token_structurally_valid=selection.token_structurally_valid,
        token_provider=selection.token_provider,
        token_duplicate_count=selection.token_duplicate_count,
        token_last_updated="not_recorded",
        token_stale_status="not_recorded",
        selected_recipient_source=selection.selected_recipient_source,
        broadcast_risk=not selection.controlled_test_mode,
        failure_reason=selection.failure_reason,
    )


@router.post("/push-token")
async def save_push_token(
    body: PushTokenRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    normalized_token = normalize_push_token(body.token)
    if normalized_token is not None and not is_structurally_valid_push_token(normalized_token):
        raise HTTPException(status_code=422, detail="Invalid Expo push token")
    current_user.push_token = normalized_token
    await db.commit()
    if normalized_token is None:
        return {"message": "Push token detached"}
    return {"message": "Push token saved"}


@router.post("", response_model=UserCreatedOut, status_code=201, include_in_schema=False)
@router.post("/", response_model=UserCreatedOut, status_code=201)
async def create_user(
    request: Request,
    body: RegisterRequest,
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    return await create_user_account(request, body, db, current_user, school_id)


@router.get("", response_model=List[UserOut], include_in_schema=False)
@router.get("/", response_model=List[UserOut])
async def get_users(
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    # Self-signups waiting for approval (or rejected) are listed by GET /users/pending.
    query = select(User).where(User.account_status == ACCOUNT_ACTIVE).order_by(User.email)
    if not is_global_admin(current_user) and current_user.school_id is None:
        raise HTTPException(status_code=403, detail="Administrator is not assigned to a school")
    scoped = resolve_school_scope(current_user, school_id)
    if scoped is not None:
        query = query.where(User.school_id == scoped)
    users = list((await db.execute(query)).scalars().all())
    rooms = await classroom_ids_by_user(db, [user.id for user in users])
    return [_user_out(user, rooms.get(user.id)) for user in users]


@router.get("/pending", response_model=List[UserOut])
async def get_pending_users(
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Self-signups waiting for approval (oldest first); email_verified shows who verified."""

    if not is_global_admin(current_user) and current_user.school_id is None:
        raise HTTPException(status_code=403, detail="Administrator is not assigned to a school")
    query = select(User).where(User.account_status == ACCOUNT_PENDING).order_by(User.id)
    scoped = resolve_school_scope(current_user, school_id)
    if scoped is not None:
        query = query.where(User.school_id == scoped)
    return [_user_out(user) for user in (await db.execute(query)).scalars().all()]


async def _pending_user(db: AsyncSession, current_user: User, user_id: int) -> User:
    user = await _managed_user(db, current_user, user_id)
    if user.account_status != ACCOUNT_PENDING:
        raise api_error(409, "NOT_PENDING", "This account is not waiting for approval.")
    return user


async def _school_name(db: AsyncSession, school_id) -> str | None:
    school = await db.get(School, school_id) if school_id is not None else None
    return school.name if school is not None else None


def _name(user: User) -> str:
    return user.full_name or email_service.display_name(user.email)


@router.post("/{user_id}/approve", response_model=UserOut)
async def approve_user(
    request: Request,
    user_id: int,
    body: ApproveUserRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Approve a verified self-signup as a teacher (with classrooms) or counselor."""

    user = await _pending_user(db, current_user, user_id)
    if not user.email_verified:
        raise api_error(409, "EMAIL_NOT_VERIFIED", "This person has not verified their email yet.")
    user.role = body.role
    user.account_status = ACCOUNT_ACTIVE
    for field, value in role_notification_defaults(body.role).items():
        setattr(user, field, value)
    added: list = []
    if body.role == "staff" and body.classroom_ids:
        added, _ = await set_teacher_classrooms(db, user, body.classroom_ids)
    await record_audit_event(
        db,
        request,
        AccountAuditAction.APPROVE_USER,
        AuditResource.USER,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=user.id,
        target=user.email,
        description="Administrator approved a self-signup.",
        metadata={"role": user.role, "classroom_ids": [str(item) for item in added]},
        school_id=user.school_id,
    )
    await db.commit()
    await db.refresh(user)
    await email_service.send_email(
        user.email,
        email_service.account_approved(
            _name(user), user.role, await _school_name(db, user.school_id)
        ),
        template="account_approved",
    )
    await notify(
        [user.id],
        NotificationType.ACCOUNT_APPROVED,
        "Your account was approved",
        "Welcome to EchoSense. You can now see your school's alerts.",
        link="/alerts",
    )
    rooms = await classroom_ids_by_user(db, [user.id])
    return _user_out(user, rooms.get(user.id))


@router.post("/{user_id}/reject", response_model=UserOut)
async def reject_user(
    request: Request,
    user_id: int,
    body: RejectUserRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Reject a self-signup. The account stays (rejected) so the email cannot sign up
    again; DELETE /users/{id} removes it."""

    user = await _pending_user(db, current_user, user_id)
    reason = None
    if body is not None and body.reason:
        reason = " ".join(body.reason.split()) or None
    user.account_status = ACCOUNT_REJECTED
    await revoke_tokens(db, user.id, ACTIVATION)
    await record_audit_event(
        db,
        request,
        AccountAuditAction.REJECT_USER,
        AuditResource.USER,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=user.id,
        target=user.email,
        description="Administrator rejected a self-signup.",
        metadata={"reason": reason},
        school_id=user.school_id,
    )
    await db.commit()
    await db.refresh(user)
    await email_service.send_email(
        user.email,
        email_service.account_rejected(_name(user), await _school_name(db, user.school_id), reason),
        template="account_rejected",
    )
    return _user_out(user)


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    request: Request,
    user_id: int,
    body: UserUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Edit a user's details (full_name). Administrators may also edit their own."""

    if user_id == current_user.id:
        user = current_user
    else:
        user = await _managed_user(db, current_user, user_id)
    changes = body.model_dump(exclude_unset=True)
    previous = {field: getattr(user, field) for field in changes}
    for field, value in changes.items():
        setattr(user, field, value)
    if previous != changes:
        await record_audit_event(
            db,
            request,
            AccountAuditAction.UPDATE_USER,
            AuditResource.USER,
            AuditStatus.SUCCESS,
            actor=current_user,
            resource_id=user.id,
            target=user.email,
            description="Administrator updated a user's details.",
            metadata={"previous_values": previous, "new_values": changes},
            school_id=user.school_id,
        )
    await db.commit()
    await db.refresh(user)
    rooms = await classroom_ids_by_user(db, [user.id])
    return _user_out(user, rooms.get(user.id))


def _user_out(user: User, classroom_ids=None) -> UserOut:
    out = UserOut.model_validate(user)
    out.classroom_ids = list(classroom_ids or [])
    return out


async def _managed_user(db: AsyncSession, current_user: User, user_id: int) -> User:
    """A user the administrator may manage: never a super admin, always their school."""

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_super_admin:
        raise HTTPException(
            status_code=403, detail="A super admin's account cannot be changed here"
        )
    if not is_global_admin(current_user) and (
        current_user.school_id is None or user.school_id != current_user.school_id
    ):
        raise HTTPException(status_code=403, detail="School access denied")
    return user


@router.put("/{user_id}/classrooms", response_model=UserOut)
async def set_user_classrooms(
    request: Request,
    user_id: int,
    body: TeacherClassroomsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Replace the classrooms a teacher sees and is pushed alerts for."""

    user = await _managed_user(db, current_user, user_id)
    added, removed = await set_teacher_classrooms(db, user, body.classroom_ids)
    if added or removed:
        await record_audit_event(
            db,
            request,
            AuditAction.ASSIGN_TEACHER_CLASSROOMS,
            AuditResource.USER,
            AuditStatus.SUCCESS,
            actor=current_user,
            resource_id=user.id,
            target=user.email,
            description="Administrator changed a teacher's classrooms.",
            metadata={
                "added_classroom_ids": [str(item) for item in added],
                "removed_classroom_ids": [str(item) for item in removed],
            },
            school_id=user.school_id,
        )
    await db.commit()
    if added or removed:
        await notify(
            [user.id],
            NotificationType.CLASSROOMS_CHANGED,
            "Your classrooms changed",
            f"An administrator updated your classrooms ({len(added)} added, "
            f"{len(removed)} removed). You now get alerts for your new rooms.",
            link="/alerts",
        )
    rooms = await classroom_ids_by_user(db, [user.id])
    return _user_out(user, rooms.get(user.id))


@router.post("/{user_id}/reset-password", response_model=PasswordResetResponse)
async def reset_user_password(
    request: Request,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """Set a temporary password; the person must choose a new one at next sign-in.

    The temporary password is returned once and never stored or logged in plain text.
    """

    if user_id == current_user.id:
        raise HTTPException(
            status_code=400, detail="Use Change password to change your own password"
        )
    user = await _managed_user(db, current_user, user_id)
    temporary_password = generate_temporary_password()
    user.hashed_password = pwd_context.hash(temporary_password)
    user.must_change_password = True
    await record_audit_event(
        db,
        request,
        AuditAction.RESET_PASSWORD,
        AuditResource.USER,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=user.id,
        target=user.email,
        description="Administrator reset a user's password to a temporary one.",
        metadata={"role": user.role},
        school_id=user.school_id,
    )
    await db.commit()
    await db.refresh(user)
    await notify(
        [user.id],
        NotificationType.PASSWORD_RESET,
        "Password reset by an administrator",
        "An administrator gave you a temporary password. Choose a new one at sign-in.",
    )
    rooms = await classroom_ids_by_user(db, [user.id])
    return PasswordResetResponse(
        user=_user_out(user, rooms.get(user.id)), temporary_password=temporary_password
    )


@router.get(
    "/notification-recipient-audit",
    response_model=NotificationRecipientAudit,
)
async def audit_notification_recipient(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    selection = await resolve_notification_recipients(
        db,
        school_id=_diagnostic_school_scope(current_user),
        emit_log=False,
    )
    audit = _notification_recipient_audit(selection)
    if selection.controlled_test_mode and (
        selection.failure_reason is not None or selection.eligible_recipient_count != 1
    ):
        raise HTTPException(status_code=409, detail=audit.model_dump())
    return audit


@router.post(
    "/provider-test/dry-run",
    response_model=ProviderTestDryRunResponse,
)
async def dry_run_provider_test(
    body: ProviderTestDryRunRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    selection = await resolve_notification_recipients(
        db,
        school_id=_diagnostic_school_scope(current_user),
        emit_log=False,
    )
    try:
        test_id = create_provider_test_dry_run(
            selection,
            confirmed_recipient_user_id=body.confirmed_recipient_user_id,
            physical_device_confirmed=body.physical_device_confirmed,
        )
    except ProviderTestGateError as exc:
        raise HTTPException(status_code=409, detail={"reason": exc.reason}) from exc

    preview = provider_test_payload_preview(test_id)
    return ProviderTestDryRunResponse(
        test_id=test_id,
        controlled_test_mode=True,
        recipient_internal_id=_recipient_internal_id(selection.recipient_user_id),
        masked_email=_mask_email(selection.recipient_email),
        role=selection.recipient_role,
        account_active_status=selection.account_active_status,
        token_present=selection.has_push_token,
        token_structurally_valid=selection.token_structurally_valid,
        token_provider=selection.token_provider,
        token_duplicate_count=selection.token_duplicate_count,
        recipient_count=1,
        payload=preview,
        payload_data_keys=sorted(PROVIDER_TEST_DATA_KEYS),
        expected_provider_submissions=1,
        expected_recipients=1,
        expected_alert_rows=0,
        expected_event_ids=0,
        expected_classroom_analytics_writes=0,
    )


@router.post(
    "/provider-test/send",
    response_model=ProviderTestSendResponse,
)
async def send_provider_test(
    body: ProviderTestSendRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    selection = await resolve_notification_recipients(
        db,
        school_id=_diagnostic_school_scope(current_user),
        emit_log=False,
    )
    try:
        token = consume_provider_test_dry_run(
            selection,
            test_id=body.test_id,
            confirmed_recipient_user_id=body.confirmed_recipient_user_id,
            physical_device_confirmed=body.physical_device_confirmed,
            approve_single_send=body.approve_single_send,
        )
    except ProviderTestGateError as exc:
        raise HTTPException(status_code=409, detail={"reason": exc.reason}) from exc

    result = await submit_expo_provider_test(token, body.test_id)
    result_message = (
        "Provider accepted the notification submission."
        if result.provider_classification == "accepted"
        else "Provider did not confirm acceptance of the notification submission."
    )
    return ProviderTestSendResponse(
        submission_timestamp=result.submission_timestamp,
        test_id=result.test_id,
        masked_recipient=_mask_email(selection.recipient_email),
        selected_recipient_count=result.selected_recipient_count,
        provider_http_status=result.provider_http_status,
        provider_classification=result.provider_classification,
        provider_ticket_id_redacted=result.provider_ticket_id_redacted,
        message_count=result.message_count,
        result_message=result_message,
    )


@router.delete("/{user_id}", status_code=204)
async def delete_user(
    request: Request,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if not is_global_admin(current_user):
        if user.is_super_admin:
            raise HTTPException(status_code=403, detail="Super-admin access required")
        if current_user.school_id is None or user.school_id != current_user.school_id:
            raise HTTPException(status_code=403, detail="School access denied")
    target_email = user.email
    target_role = user.role
    rooms = await classroom_ids_by_user(db, [user.id])
    await require_advisers_remain(db, user.id, rooms.get(user.id, []))
    await db.delete(user)
    await record_audit_event(
        db,
        request,
        AuditAction.DELETE_USER,
        AuditResource.USER,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=user_id,
        target=target_email,
        description="Administrator deleted a user account.",
        metadata={"role": target_role},
        school_id=user.school_id,
    )
    await db.commit()


@admin_router.post("/users/{user_id}/resend-welcome", response_model=UserCreatedOut)
async def resend_welcome(
    request: Request,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """New temporary password (72 h) and activation link (24 h); earlier ones stop working."""

    user = await _managed_user(db, current_user, user_id)
    if user.email_verified and not user.must_change_password:
        raise api_error(409, "ALREADY_ACTIVE", "This account is already active.")
    temporary_password = generate_strong_temporary_password()
    user.hashed_password = pwd_context.hash(temporary_password)
    user.must_change_password = True
    user.temp_password_expires_at = datetime.now(timezone.utc) + TEMP_PASSWORD_TTL
    raw_token = await issue_token(db, user, ACTIVATION)
    await record_audit_event(
        db,
        request,
        AccountAuditAction.WELCOME_EMAIL_RESENT,
        AuditResource.USER,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=user.id,
        target=user.email,
        description="Administrator resent the welcome email with a new temporary password.",
        metadata={"role": user.role},
        school_id=user.school_id,
    )
    await record_audit_event(
        db,
        request,
        AccountAuditAction.TEMP_PASSWORD_ISSUED,
        AuditResource.USER,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=user.id,
        target=user.email,
        description="A temporary password and activation link were issued (72 h / 24 h).",
        metadata={"reason": "welcome_resent"},
        school_id=user.school_id,
    )
    await db.commit()
    await db.refresh(user)
    result = await send_welcome_email(db, user, temporary_password, raw_token)
    rooms = await classroom_ids_by_user(db, [user.id])
    return UserCreatedOut(
        **_user_out(user, rooms.get(user.id)).model_dump(), welcome_email_status=result.status
    )
