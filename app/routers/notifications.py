"""In-app notifications: list, unread count, mark read, and a live SSE stream.

Exempt from the forced-password-change gate (like /auth/me), so the bell still works
while a person must change their password. Everyone only ever sees their own rows.
"""

import asyncio
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_db
from app.models.notification import Notification
from app.models.user import User
from app.routers.auth import get_authenticated_user
from app.services.notification_service import (
    format_sse,
    hub,
    publish_unread_count,
    serialize_notification,
    unread_count,
)

router = APIRouter(prefix="/notifications", tags=["Notifications"])

HEARTBEAT_SECONDS = 20.0


class NotificationReadUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_read: StrictBool


@router.get("/stream")
async def notification_stream(authorization: Optional[str] = Header(default=None)):
    """Server-Sent Events: "notification" (a row) and "unread_count" ({count});
    a comment heartbeat every 20 s. Send Authorization: Bearer <token>."""

    # A short-lived session: the stream must not hold a database connection open.
    async with AsyncSessionLocal() as db:
        user = await get_authenticated_user(authorization, db)
        user_id = user.id
        initial_count = await unread_count(db, user_id)

    queue = hub.subscribe(user_id)

    async def events():
        try:
            yield format_sse("unread_count", {"count": initial_count})
            while True:
                try:
                    event, data = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                yield format_sse(event, data)
        finally:
            hub.unsubscribe(user_id, queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("")
@router.get("/", include_in_schema=False)
async def list_notifications(
    unread_only: bool = False,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_authenticated_user),
):
    query = select(Notification).where(Notification.user_id == current_user.id)
    if unread_only:
        query = query.where(Notification.is_read.is_(False))
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = (
        (
            await db.execute(
                query.order_by(Notification.created_at.desc(), Notification.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [serialize_notification(row) for row in rows],
        "total": int(total or 0),
        "unread_count": await unread_count(db, current_user.id),
    }


@router.get("/unread-count")
async def get_unread_count(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_authenticated_user),
):
    return {"count": await unread_count(db, current_user.id)}


@router.post("/read-all")
async def mark_all_read(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_authenticated_user),
):
    result = await db.execute(
        update(Notification)
        .where(Notification.user_id == current_user.id, Notification.is_read.is_(False))
        .values(is_read=True, read_at=datetime.now(timezone.utc))
    )
    await db.commit()
    await publish_unread_count(db, current_user.id)
    return {"updated": result.rowcount or 0}


@router.patch("/{notification_id}")
async def set_notification_read(
    notification_id: int,
    body: NotificationReadUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_authenticated_user),
):
    row = await db.scalar(
        select(Notification).where(
            Notification.id == notification_id, Notification.user_id == current_user.id
        )
    )
    if row is None:
        # Someone else's notification answers exactly like a missing one.
        raise HTTPException(status_code=404, detail="Notification not found")
    if row.is_read != body.is_read:
        row.is_read = body.is_read
        row.read_at = datetime.now(timezone.utc) if body.is_read else None
        await db.commit()
        await db.refresh(row)
        await publish_unread_count(db, current_user.id)
    return serialize_notification(row)
