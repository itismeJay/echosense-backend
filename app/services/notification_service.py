"""In-app notifications: saved per user and pushed live to that user's open SSE streams.

Phone push (Expo) is separate and unchanged: each user's notify_* switches still decide
it. In-app rows are always created for the recipients chosen here.

The live hub is in-process (one asyncio.Queue per open stream). The backend runs as a
single process on Render; with several processes a stream only sees notifications
created by its own process, while the rows and the unread count stay correct.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Iterable
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.alert import Alert
from app.models.classroom_teacher import ClassroomTeacher
from app.models.notification import Notification
from app.models.user import User
from app.services.school_access import ROOM_SCOPED_ROLES

logger = logging.getLogger(__name__)

STREAM_QUEUE_SIZE = 100


class NotificationType:
    ALERT_NEW = "alert_new"
    ALERT_REVIEWED = "alert_reviewed"
    ALERT_REMINDER = "alert_reminder"
    USER_CREATED = "user_created"
    PASSWORD_CHANGED = "password_changed"
    PASSWORD_RESET = "password_reset"
    CLASSROOMS_CHANGED = "classrooms_changed"
    SIGNUP_PENDING = "signup_pending"
    ACCOUNT_APPROVED = "account_approved"


def serialize_notification(row: Notification) -> dict:
    return {
        "id": row.id,
        "user_id": row.user_id,
        "type": row.type,
        "title": row.title,
        "body": row.body,
        "link": row.link,
        "alert_id": row.alert_id,
        "severity": row.severity,
        "action_needed": row.action_needed,
        "is_read": row.is_read,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "read_at": row.read_at.isoformat() if row.read_at else None,
    }


class NotificationHub:
    """user_id -> the queues of that user's open streams (several tabs each)."""

    def __init__(self) -> None:
        self._streams: dict[int, set[asyncio.Queue]] = defaultdict(set)

    def subscribe(self, user_id: int) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=STREAM_QUEUE_SIZE)
        self._streams[user_id].add(queue)
        return queue

    def unsubscribe(self, user_id: int, queue: asyncio.Queue) -> None:
        queues = self._streams.get(user_id)
        if queues is None:
            return
        queues.discard(queue)
        if not queues:
            self._streams.pop(user_id, None)

    def stream_count(self, user_id: int | None = None) -> int:
        if user_id is not None:
            return len(self._streams.get(user_id, ()))
        return sum(len(queues) for queues in self._streams.values())

    def publish(self, user_id: int, event: str, data: dict) -> None:
        for queue in list(self._streams.get(user_id, ())):
            try:
                queue.put_nowait((event, data))
            except asyncio.QueueFull:
                # A stalled client: drop the event; the next unread_count resyncs it.
                logger.warning("[NOTIFY] stream queue full user_id=%s", user_id)


hub = NotificationHub()


def format_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def unread_count(db: AsyncSession, user_id: int) -> int:
    return int(
        await db.scalar(
            select(func.count(Notification.id)).where(
                Notification.user_id == user_id, Notification.is_read.is_(False)
            )
        )
        or 0
    )


async def publish_unread_count(db: AsyncSession, user_id: int) -> None:
    if hub.stream_count(user_id):
        hub.publish(user_id, "unread_count", {"count": await unread_count(db, user_id)})


async def notify(
    user_ids: Iterable[int],
    type: str,
    title: str,
    body: str = "",
    link: str | None = None,
    alert_id: int | None = None,
) -> list[int]:
    """Save one row per user and push it live. Never raises: a notification failure
    must not break the request or job that triggered it. Returns the new row ids."""

    recipients = sorted({int(user_id) for user_id in user_ids if user_id is not None})
    if not recipients:
        return []
    try:
        async with AsyncSessionLocal() as db:
            severity, action_needed = None, None
            if alert_id is not None:
                alert = await db.get(Alert, alert_id)
                if alert is not None:
                    severity = (alert.severity or "").lower() or None
                    action_needed = bool(alert.action_needed)
            rows = [
                Notification(
                    user_id=user_id,
                    type=type,
                    title=title[:200],
                    body=(body or "")[:1000],
                    link=link,
                    alert_id=alert_id,
                    severity=severity,
                    action_needed=action_needed,
                )
                for user_id in recipients
            ]
            db.add_all(rows)
            await db.commit()
            for row in rows:
                await db.refresh(row)
                hub.publish(row.user_id, "notification", serialize_notification(row))
                await publish_unread_count(db, row.user_id)
            return [row.id for row in rows]
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("[NOTIFY] failed type=%s reason=%s", type, exc.__class__.__name__)
        return []


# ── Recipients (the existing alert routing, for in-app rows) ────────────────────


async def alert_recipient_ids(
    db: AsyncSession,
    *,
    school_id: UUID | None,
    classroom_id: UUID | None,
    severity: str | None,
    action_needed: bool,
    needs_review: bool,
) -> list[int]:
    """HIGH or action_needed: the room's adviser(s) + the school's counselors.
    MEDIUM: the room's adviser(s). LOW and needs_review: nobody."""

    if needs_review:
        return []
    level = (severity or "").upper()
    escalate = action_needed or level == "HIGH"
    if not escalate and level != "MEDIUM":
        return []
    who = []
    if classroom_id is not None:
        advisers = select(ClassroomTeacher.user_id).where(
            ClassroomTeacher.classroom_id == classroom_id
        )
        who.append(and_(User.role.in_(ROOM_SCOPED_ROLES), User.id.in_(advisers)))
    if escalate and school_id is not None:
        who.append(User.role == "counselor")
    if not who:
        return []
    query = select(User.id).where(or_(*who))
    if school_id is not None:
        query = query.where(User.school_id == school_id)
    return list((await db.execute(query)).scalars().all())


async def alert_viewer_ids(
    db: AsyncSession, *, school_id: UUID | None, classroom_id: UUID | None
) -> list[int]:
    """Everyone who may see the alert: the room's teachers, the school's admins and
    counselors, and the super admins (same scope as GET /alerts)."""

    who = [User.is_super_admin.is_(True)]
    if school_id is not None:
        school_wide = and_(User.school_id == school_id, User.role.in_(("admin", "counselor")))
        who.append(school_wide)
        if classroom_id is not None:
            advisers = select(ClassroomTeacher.user_id).where(
                ClassroomTeacher.classroom_id == classroom_id
            )
            who.append(
                and_(
                    User.school_id == school_id,
                    User.role.in_(ROOM_SCOPED_ROLES),
                    User.id.in_(advisers),
                )
            )
    return list((await db.execute(select(User.id).where(or_(*who)))).scalars().all())


async def admin_ids_for_school(db: AsyncSession, school_id: UUID | None) -> list[int]:
    """The school's admins plus the super admins."""

    query = select(User.id).where(
        or_(
            User.is_super_admin.is_(True),
            and_(User.role == "admin", User.school_id == school_id)
            if school_id is not None
            else User.is_super_admin.is_(True),
        )
    )
    return list((await db.execute(query)).scalars().all())


def alert_place(alert) -> str:
    return alert.classroom_name_snapshot or alert.location or "a classroom"


def alert_level(alert) -> str:
    return "HIGH" if alert.action_needed else (alert.severity or "").upper()


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
