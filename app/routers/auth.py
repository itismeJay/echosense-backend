from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from jose import jwt, JWTError
from passlib.context import CryptContext
from app.config import settings
from app.database import get_db
from app.models.user import User
from app.models.school import School
from app.models.user_token import ACTIVATION, PASSWORD_RESET
from app.schemas.user import (
    EMAIL_PATTERN,
    PASSWORD_MAX_BYTES,
    PASSWORD_MIN_LENGTH,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    MessageResponse,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserCreatedOut,
    UserOut,
    VerifyEmailRequest,
)
from app.services import email as email_service
from app.services.account_tokens import (
    RESET_RATE_LIMIT,
    TEMP_PASSWORD_TTL,
    api_error,
    consume_token,
    generate_strong_temporary_password,
    issue_token,
    recent_reset_requests,
    revoke_tokens,
)
from app.services.notification_service import (
    NotificationType,
    admin_ids_for_school,
    notify,
)
from app.services.audit import (
    AuditAction,
    AuditResource,
    AuditStatus,
    extract_ip_address,
    record_audit_event,
)
from app.services.login_rate_limit import login_rate_limiter
from app.services.school_access import is_global_admin

router = APIRouter(prefix="/auth", tags=["Auth"])

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
ALGORITHM = "HS256"
TOKEN_EXPIRE_HOURS = 24
ALERT_REVIEWER_ROLES = frozenset({"admin", "staff", "counselor"})
REPORT_VIEWER_ROLES = frozenset({"admin", "counselor"})
PASSWORD_CHANGE_REQUIRED = "password_change_required"
SCHOOL_INACTIVE = "school_inactive"
FORGOT_PASSWORD_MESSAGE = (
    "If an account exists for that email, a password reset link has been sent."
)


class AccountAuditAction:
    """Activity-log action names for the email flows (stored as plain strings)."""

    TEMP_PASSWORD_ISSUED = "TEMP_PASSWORD_ISSUED"
    WELCOME_EMAIL_RESENT = "WELCOME_EMAIL_RESENT"
    EMAIL_VERIFIED = "EMAIL_VERIFIED"
    FORGOT_PASSWORD_REQUESTED = "FORGOT_PASSWORD_REQUESTED"
    PASSWORD_RESET = "PASSWORD_RESET"


def belongs_to_inactive_school(user: User) -> bool:
    if is_global_admin(user):
        return False
    return user.school is not None and not user.school.is_active


async def resolve_new_user_scope(
    body: RegisterRequest,
    current_user: User,
    db: AsyncSession,
    scope_school_id: UUID | None = None,
) -> tuple[UUID | None, bool]:
    """The school and super-admin flag for a new account.

    `scope_school_id` is the school a super admin has entered (the ?school_id query the
    dashboard adds to every request). Inside a school, the new account always belongs to
    that school and can never be a super admin.
    """

    if body.is_super_admin is not True:
        is_super_admin = False
    elif not is_global_admin(current_user):
        raise HTTPException(status_code=403, detail="Super-admin access required")
    elif scope_school_id is not None:
        raise HTTPException(
            status_code=422,
            detail="A super admin cannot be created inside a school",
        )
    else:
        is_super_admin = True
    if is_global_admin(current_user):
        if (
            scope_school_id is not None
            and body.school_id is not None
            and body.school_id != scope_school_id
        ):
            raise HTTPException(
                status_code=422,
                detail="school_id does not match the school you are viewing",
            )
        school_id = body.school_id or scope_school_id
        if school_id is None and not is_super_admin:
            raise HTTPException(
                status_code=422,
                detail="school_id is required for users who are not super admins",
            )
    else:
        if current_user.school_id is None:
            raise HTTPException(status_code=403, detail="Administrator is not assigned to a school")
        for requested in (body.school_id, scope_school_id):
            if requested is not None and requested != current_user.school_id:
                raise HTTPException(status_code=403, detail="School access denied")
        school_id = current_user.school_id
    if school_id is not None:
        school = await db.get(School, school_id)
        if school is None:
            raise HTTPException(status_code=404, detail="School not found")
        if not school.is_active:
            raise HTTPException(status_code=409, detail="School is inactive")
    return school_id, is_super_admin


async def find_user_by_email(db: AsyncSession, email: str) -> User | None:
    """Exact match first, then a case-insensitive match only when it is unambiguous."""

    exact = await db.execute(select(User).where(User.email == email))
    user = exact.scalar_one_or_none()
    if user is not None:
        return user
    folded = await db.execute(select(User).where(func.lower(User.email) == email.lower()).limit(2))
    matches = folded.scalars().all()
    return matches[0] if len(matches) == 1 else None


async def create_user_account(
    request: Request,
    body: RegisterRequest,
    db: AsyncSession,
    current_user: User,
    scope_school_id: UUID | None = None,
) -> UserCreatedOut:
    existing = await db.execute(
        select(User.id).where(func.lower(User.email) == body.email).limit(1)
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(status_code=409, detail="Email already registered")

    school_id, is_super_admin = await resolve_new_user_scope(
        body, current_user, db, scope_school_id
    )

    # The server picks the temporary password and emails it; any password sent is ignored.
    temporary_password = generate_strong_temporary_password()
    user = User(
        email=body.email,
        hashed_password=pwd_context.hash(temporary_password),
        role=body.role,
        school_id=school_id,
        is_super_admin=is_super_admin,
        must_change_password=True,
        email_verified=False,
        temp_password_expires_at=datetime.now(timezone.utc) + TEMP_PASSWORD_TTL,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Email already registered") from exc
    await record_audit_event(
        db,
        request,
        AuditAction.CREATE_USER,
        AuditResource.USER,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=user.id,
        target=user.email,
        description="Administrator created a user account.",
        metadata={"role": user.role, "is_super_admin": user.is_super_admin},
        school_id=user.school_id,
    )
    raw_token = await issue_token(db, user, ACTIVATION)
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
        metadata={"reason": "account_created"},
        school_id=user.school_id,
    )
    await db.commit()
    await db.refresh(user)
    result = await send_welcome_email(db, user, temporary_password, raw_token)
    await notify(
        [uid for uid in await admin_ids_for_school(db, user.school_id) if uid != current_user.id],
        NotificationType.USER_CREATED,
        "New user created",
        f"{current_user.email} created {user.email} ({user.role}).",
        link="/users",
    )
    return UserCreatedOut(
        **UserOut.model_validate(user).model_dump(), welcome_email_status=result.status
    )


async def send_welcome_email(db: AsyncSession, user: User, temporary_password: str, raw_token: str):
    school = await db.get(School, user.school_id) if user.school_id is not None else None
    school_name = school.name if school is not None else None
    return await email_service.send_email(
        user.email,
        email_service.welcome_activation(user.email, temporary_password, raw_token, school_name),
        template="welcome_activation",
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def create_token(user: User) -> str:
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "role": user.role,
        "iat": int(datetime.now(timezone.utc).timestamp()),
        "exp": datetime.now(timezone.utc) + timedelta(hours=TOKEN_EXPIRE_HOURS),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")


async def get_authenticated_user(
    authorization: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Resolve the bearer token without account-state gates; only for exempt routes."""

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid token")
    payload = decode_token(authorization.removeprefix("Bearer "))
    subject = payload.get("sub")
    if not isinstance(subject, str) or not subject.isascii() or not subject.isdigit():
        raise HTTPException(status_code=401, detail="Invalid token")
    result = await db.execute(select(User).where(User.id == int(subject)))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Invalid token")
    # A password reset ends every session that started before it.
    if user.password_changed_at is not None:
        issued_at = payload.get("iat")
        changed = int(_aware(user.password_changed_at).timestamp())
        if not isinstance(issued_at, int) or issued_at < changed:
            raise HTTPException(status_code=401, detail="Invalid token")
    # Also revokes tokens issued before the school was deactivated.
    if belongs_to_inactive_school(user):
        raise HTTPException(status_code=403, detail=SCHOOL_INACTIVE)
    return user


async def get_current_user(user: User = Depends(get_authenticated_user)) -> User:
    if user.must_change_password:
        raise HTTPException(status_code=403, detail=PASSWORD_CHANGE_REQUIRED)
    return user


async def require_admin(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    if current_user.role != "admin":
        await record_audit_event(
            db,
            request,
            AuditAction.PERMISSION_DENIED,
            AuditResource.SECURITY,
            AuditStatus.FAILURE,
            actor=current_user,
            target=request.url.path,
            description="User was denied access to an administrative operation.",
            metadata={"method": request.method},
        )
        await db.commit()
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


async def require_super_admin(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    if not is_global_admin(current_user):
        await record_audit_event(
            db,
            request,
            AuditAction.PERMISSION_DENIED,
            AuditResource.SECURITY,
            AuditStatus.FAILURE,
            actor=current_user,
            target=request.url.path,
            description="User was denied access to a super-admin operation.",
            metadata={"method": request.method},
        )
        await db.commit()
        raise HTTPException(status_code=403, detail="Super-admin access required")
    return current_user


async def require_alert_reviewer(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    if current_user.role not in ALERT_REVIEWER_ROLES:
        await record_audit_event(
            db,
            request,
            AuditAction.PERMISSION_DENIED,
            AuditResource.SECURITY,
            AuditStatus.FAILURE,
            actor=current_user,
            target=request.url.path,
            description="User was denied access to alert evidence.",
            metadata={"method": request.method},
        )
        await db.commit()
        raise HTTPException(status_code=403, detail="Alert reviewer access required")
    return current_user


async def require_admin_or_counselor(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Reports and report analytics: admins and counselors, never staff."""
    if current_user.role not in REPORT_VIEWER_ROLES:
        await record_audit_event(
            db,
            request,
            AuditAction.PERMISSION_DENIED,
            AuditResource.SECURITY,
            AuditStatus.FAILURE,
            actor=current_user,
            target=request.url.path,
            description="User was denied access to a restricted report operation.",
            metadata={"method": request.method},
        )
        await db.commit()
        raise HTTPException(status_code=403, detail="Admin or counselor access required")
    return current_user


@router.post("/login", response_model=TokenResponse)
async def login(
    request: Request,
    body: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    client_ip = extract_ip_address(request)
    retry_after = login_rate_limiter.retry_after(body.email, client_ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many failed sign-in attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    user = await find_user_by_email(db, body.email)

    if not user or not pwd_context.verify(body.password, user.hashed_password):
        login_rate_limiter.record_failure(body.email, client_ip)
        await record_audit_event(
            db,
            request,
            AuditAction.LOGIN_FAILED,
            AuditResource.AUTHENTICATION,
            AuditStatus.FAILURE,
            actor_email=body.email,
            description="Login attempt failed.",
        )
        await db.commit()
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Checked only after the password, so the school state is not disclosed to guessers.
    if belongs_to_inactive_school(user):
        await record_audit_event(
            db,
            request,
            AuditAction.LOGIN_FAILED,
            AuditResource.AUTHENTICATION,
            AuditStatus.FAILURE,
            actor=user,
            description="Login refused because the user's school is inactive.",
            metadata={"reason": SCHOOL_INACTIVE},
        )
        await db.commit()
        raise HTTPException(status_code=403, detail=SCHOOL_INACTIVE)

    if not user.email_verified:
        await _login_refused(db, request, user, "EMAIL_NOT_VERIFIED")
        raise api_error(
            403,
            "EMAIL_NOT_VERIFIED",
            "Activate your account with the link in your welcome email first.",
        )
    if (
        user.must_change_password
        and user.temp_password_expires_at is not None
        and _aware(user.temp_password_expires_at) <= datetime.now(timezone.utc)
    ):
        await _login_refused(db, request, user, "TEMP_PASSWORD_EXPIRED")
        raise api_error(
            403,
            "TEMP_PASSWORD_EXPIRED",
            "Your temporary password has expired. Ask your administrator to resend it.",
        )

    login_rate_limiter.record_success(body.email, client_ip)
    access_token = create_token(user)
    await record_audit_event(
        db,
        request,
        AuditAction.LOGIN,
        AuditResource.AUTHENTICATION,
        AuditStatus.SUCCESS,
        actor=user,
        description="User signed in successfully.",
    )
    await db.commit()
    return TokenResponse(
        access_token=access_token,
        must_change_password=user.must_change_password,
        user=UserOut.model_validate(user),
    )


async def _login_refused(db: AsyncSession, request: Request, user: User, reason: str) -> None:
    await record_audit_event(
        db,
        request,
        AuditAction.LOGIN_FAILED,
        AuditResource.AUTHENTICATION,
        AuditStatus.FAILURE,
        actor=user,
        description="Login refused until the account is activated or its password renewed.",
        metadata={"reason": reason},
    )
    await db.commit()


@router.get("/me", response_model=UserOut)
async def me(current_user: User = Depends(get_authenticated_user)):
    # Exempt from the password-change gate so clients can render the change form.
    return UserOut.model_validate(current_user)


@router.post("/change-password", response_model=UserOut)
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_authenticated_user),
):
    if not pwd_context.verify(body.current_password, current_user.hashed_password):
        await record_audit_event(
            db,
            request,
            AuditAction.CHANGE_PASSWORD_FAILED,
            AuditResource.AUTHENTICATION,
            AuditStatus.FAILURE,
            actor=current_user,
            description="Password change rejected: current password did not match.",
        )
        await db.commit()
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    was_temporary = current_user.must_change_password
    current_user.hashed_password = pwd_context.hash(body.new_password)
    current_user.must_change_password = False
    current_user.temp_password_expires_at = None
    await record_audit_event(
        db,
        request,
        AuditAction.CHANGE_PASSWORD,
        AuditResource.AUTHENTICATION,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=current_user.id,
        description="User changed their password.",
        metadata={"was_temporary": was_temporary},
    )
    await db.commit()
    await db.refresh(current_user)
    await announce_password_changed(current_user, "You changed your password.")
    return UserOut.model_validate(current_user)


async def announce_password_changed(user: User, body: str) -> None:
    """Security email + in-app notification to the account owner."""

    await email_service.send_email(
        user.email,
        email_service.password_changed(user.email, datetime.now(timezone.utc)),
        template="password_changed",
    )
    await notify([user.id], NotificationType.PASSWORD_CHANGED, "Password changed", body)


@router.post("/verify-email", response_model=MessageResponse)
async def verify_email(
    request: Request,
    body: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db),
):
    user = await consume_token(db, body.token, ACTIVATION)
    user.email_verified = True
    await record_audit_event(
        db,
        request,
        AccountAuditAction.EMAIL_VERIFIED,
        AuditResource.AUTHENTICATION,
        AuditStatus.SUCCESS,
        actor=user,
        resource_id=user.id,
        description="User activated their account from the welcome email.",
    )
    await db.commit()
    return MessageResponse(
        message="Your account is active. Sign in with the temporary password from your email."
    )


async def _send_reset_email(email: str, raw_token: str) -> None:
    await email_service.send_email(
        email, email_service.password_reset(email, raw_token), template="password_reset"
    )


@router.post("/forgot-password", response_model=MessageResponse)
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Always the same answer, whether or not the account exists."""

    email = body.email.lower()
    user = await find_user_by_email(db, email) if EMAIL_PATTERN.fullmatch(email) else None
    if user is not None and not belongs_to_inactive_school(user):
        limited = await recent_reset_requests(db, user.id) >= RESET_RATE_LIMIT
        raw_token = None if limited else await issue_token(db, user, PASSWORD_RESET)
        await record_audit_event(
            db,
            request,
            AccountAuditAction.FORGOT_PASSWORD_REQUESTED,
            AuditResource.AUTHENTICATION,
            AuditStatus.FAILURE if limited else AuditStatus.SUCCESS,
            actor=user,
            resource_id=user.id,
            description=(
                "Password reset request ignored: too many in 15 minutes."
                if limited
                else "User requested a password reset link."
            ),
            metadata={"rate_limited": limited},
        )
        await db.commit()
        if raw_token is not None:
            # Sent after the response, so timing does not reveal whether the account exists.
            background_tasks.add_task(_send_reset_email, user.email, raw_token)
    return MessageResponse(message=FORGOT_PASSWORD_MESSAGE)


def check_password_strength(password: str) -> None:
    if (
        len(password) < PASSWORD_MIN_LENGTH
        or len(password.encode("utf-8")) > PASSWORD_MAX_BYTES
        or not any(char.isalpha() for char in password)
        or not any(char.isdigit() for char in password)
    ):
        raise api_error(
            400,
            "WEAK_PASSWORD",
            f"Use at least {PASSWORD_MIN_LENGTH} characters with a letter and a number.",
        )


@router.post("/reset-password", response_model=MessageResponse)
async def reset_password(
    request: Request,
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    check_password_strength(body.new_password)
    user = await consume_token(db, body.token, PASSWORD_RESET)
    now = datetime.now(timezone.utc)
    user.hashed_password = pwd_context.hash(body.new_password)
    user.must_change_password = False
    user.temp_password_expires_at = None
    # The link proved the person controls the mailbox.
    user.email_verified = True
    # Ends every session that started before the reset.
    user.password_changed_at = now
    await revoke_tokens(db, user.id, PASSWORD_RESET)
    await record_audit_event(
        db,
        request,
        AccountAuditAction.PASSWORD_RESET,
        AuditResource.AUTHENTICATION,
        AuditStatus.SUCCESS,
        actor=user,
        resource_id=user.id,
        description="User reset their password from an emailed link.",
    )
    await db.commit()
    await announce_password_changed(user, "Your password was reset from an emailed link.")
    return MessageResponse(message="Your password was reset. Sign in with your new password.")


@router.post("/register", response_model=UserCreatedOut, status_code=201)
async def register(
    request: Request,
    body: RegisterRequest,
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    return await create_user_account(request, body, db, current_user, school_id)
