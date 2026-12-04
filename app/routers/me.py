"""The signed-in user's own settings."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.user import User
from app.routers.auth import get_current_user
from app.schemas.user import NotificationSettings, NotificationSettingsUpdate
from app.services.audit import AuditAction, AuditResource, AuditStatus, record_audit_event

router = APIRouter(prefix="/me", tags=["Me"])


@router.get("/notification-settings", response_model=NotificationSettings)
async def get_notification_settings(current_user: User = Depends(get_current_user)):
    return NotificationSettings.model_validate(current_user)


@router.patch("/notification-settings", response_model=NotificationSettings)
async def update_notification_settings(
    request: Request,
    body: NotificationSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    previous: dict = {}
    updated: dict = {}
    for field, value in body.model_dump(exclude_none=True).items():
        if getattr(current_user, field) != value:
            previous[field] = getattr(current_user, field)
            updated[field] = value
            setattr(current_user, field, value)
    if updated:
        await record_audit_event(
            db,
            request,
            AuditAction.UPDATE_SETTINGS,
            AuditResource.USER,
            AuditStatus.SUCCESS,
            actor=current_user,
            resource_id=current_user.id,
            target="Notification settings",
            description="User updated their notification settings.",
            metadata={
                "changed_fields": sorted(updated),
                "previous_values": previous,
                "new_values": updated,
            },
            school_id=current_user.school_id,
        )
    await db.commit()
    await db.refresh(current_user)
    return NotificationSettings.model_validate(current_user)
