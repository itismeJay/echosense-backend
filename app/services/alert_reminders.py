"""Reminder for HIGH / action_needed alerts nobody acknowledged in time.

Runs every ALERT_REMINDER_INTERVAL_MINUTES (APScheduler, Asia/Manila). Each alert gets at
most one reminder: alerts.reminder_sent_at is claimed with one conditional UPDATE, so even
two processes running the job at once cannot both send it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import or_, update

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.alert import Alert
from app.services.notification_service import (
    NotificationType,
    alert_place,
    alert_recipient_ids,
    notify,
)

logger = logging.getLogger(__name__)

JOB_ID = "unacknowledged_alert_reminders"
# Older alerts are history, not something to remind about (e.g. on the first run after
# this job is deployed).
MAX_ALERT_AGE = timedelta(hours=24)


async def send_unacknowledged_reminders(threshold_minutes: int | None = None) -> list[int]:
    """Send one reminder per overdue alert; returns the alert ids reminded this run."""

    minutes = (
        settings.ALERT_REMINDER_THRESHOLD_MINUTES
        if threshold_minutes is None
        else threshold_minutes
    )
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    async with AsyncSessionLocal() as db:
        claimed = (
            (
                await db.execute(
                    update(Alert)
                    .where(
                        Alert.reminder_sent_at.is_(None),
                        Alert.acknowledged_at.is_(None),
                        Alert.status == "active",
                        Alert.needs_review.is_(False),
                        or_(Alert.action_needed.is_(True), Alert.severity.ilike("high")),
                        Alert.created_at <= cutoff,
                        Alert.created_at >= datetime.now(timezone.utc) - MAX_ALERT_AGE,
                    )
                    .values(reminder_sent_at=datetime.now(timezone.utc))
                    .returning(Alert.id)
                )
            )
            .scalars()
            .all()
        )
        await db.commit()
        for alert_id in claimed:
            alert = await db.get(Alert, alert_id)
            recipients = await alert_recipient_ids(
                db,
                school_id=alert.school_id,
                classroom_id=alert.classroom_id,
                severity=alert.severity,
                action_needed=bool(alert.action_needed),
                needs_review=False,
            )
            await notify(
                recipients,
                NotificationType.ALERT_REMINDER,
                f"Reminder: alert in {alert_place(alert)} still needs review",
                f"Nobody has acknowledged this alert for over {minutes} minutes.",
                link=f"/alerts/{alert.id}",
                alert_id=alert.id,
            )
    if claimed:
        logger.info("[REMINDER] sent alerts=%s", len(claimed))
    return list(claimed)


async def _run_job() -> None:
    try:
        await send_unacknowledged_reminders()
    except Exception as exc:
        logger.warning("[REMINDER] job failed reason=%s", type(exc).__name__)


def build_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="Asia/Manila")
    scheduler.add_job(
        _run_job,
        "interval",
        minutes=settings.ALERT_REMINDER_INTERVAL_MINUTES,
        id=JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    return scheduler
