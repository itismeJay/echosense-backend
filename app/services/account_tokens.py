"""Single-use emailed tokens (activation, password reset) and strong temp passwords.

The raw token only ever travels in the email link; the database keeps its SHA-256 hash.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.models.user_token import ACTIVATION, PASSWORD_RESET, UserToken

ACTIVATION_TTL = timedelta(hours=24)
RESET_TTL = timedelta(minutes=30)
TEMP_PASSWORD_TTL = timedelta(hours=72)
RESET_RATE_LIMIT = 3
RESET_RATE_WINDOW = timedelta(minutes=15)

# Unambiguous characters; symbols that are safe in HTML, URLs and copy-paste.
_UPPER = "ABCDEFGHJKMNPQRSTUVWXYZ"
_LOWER = "abcdefghjkmnpqrstuvwxyz"
_DIGITS = "23456789"
_SYMBOLS = "!@#$%*?-_+="
TEMP_PASSWORD_LENGTH = 14

__all__ = [
    "ACTIVATION",
    "PASSWORD_RESET",
    "api_error",
    "generate_strong_temporary_password",
    "issue_token",
    "consume_token",
    "hash_token",
]


def api_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def generate_strong_temporary_password(length: int = TEMP_PASSWORD_LENGTH) -> str:
    """At least one upper, lower, digit and symbol; cryptographically random."""

    length = max(length, 12)
    pool = _UPPER + _LOWER + _DIGITS + _SYMBOLS
    chars = [
        secrets.choice(_UPPER),
        secrets.choice(_LOWER),
        secrets.choice(_DIGITS),
        secrets.choice(_SYMBOLS),
    ]
    chars += [secrets.choice(pool) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def revoke_tokens(db: AsyncSession, user_id: int, purpose: str) -> None:
    await db.execute(
        update(UserToken)
        .where(
            UserToken.user_id == user_id,
            UserToken.purpose == purpose,
            UserToken.used_at.is_(None),
            UserToken.revoked_at.is_(None),
        )
        .values(revoked_at=_now())
    )


async def issue_token(db: AsyncSession, user: User, purpose: str) -> str:
    """Revoke the user's earlier unused tokens of this purpose and add a new one.
    Returns the raw token (for the email only). The caller commits."""

    await revoke_tokens(db, user.id, purpose)
    raw = secrets.token_urlsafe(32)
    ttl = ACTIVATION_TTL if purpose == ACTIVATION else RESET_TTL
    db.add(
        UserToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=hash_token(raw),
            expires_at=_now() + ttl,
        )
    )
    await db.flush()
    return raw


async def recent_reset_requests(db: AsyncSession, user_id: int) -> int:
    return int(
        await db.scalar(
            select(func.count(UserToken.id)).where(
                UserToken.user_id == user_id,
                UserToken.purpose == PASSWORD_RESET,
                UserToken.created_at > _now() - RESET_RATE_WINDOW,
            )
        )
        or 0
    )


async def consume_token(db: AsyncSession, raw: str | None, purpose: str) -> User:
    """Mark the token used and return its user, or raise 400 TOKEN_INVALID /
    TOKEN_EXPIRED / TOKEN_USED. The row is locked so it works only once."""

    if not isinstance(raw, str) or not raw or len(raw) > 200:
        raise api_error(400, "TOKEN_INVALID", "This link is not valid.")
    token = await db.scalar(
        select(UserToken)
        .where(UserToken.token_hash == hash_token(raw), UserToken.purpose == purpose)
        .with_for_update()
    )
    if token is None or token.revoked_at is not None:
        raise api_error(400, "TOKEN_INVALID", "This link is not valid. Request a new one.")
    if token.used_at is not None:
        raise api_error(400, "TOKEN_USED", "This link was already used.")
    if _aware(token.expires_at) <= _now():
        raise api_error(400, "TOKEN_EXPIRED", "This link has expired. Request a new one.")
    user = await db.get(User, token.user_id)
    if user is None:
        raise api_error(400, "TOKEN_INVALID", "This link is not valid.")
    token.used_at = _now()
    return user
