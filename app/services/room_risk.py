"""Room risk: a weighted score of a room's alerts over a period, its level and its trend.

Formula (docs/room_risk.md): score = HIGH x 3 + MEDIUM x 2 + LOW x 1, counting the
period's alerts except needs_review ones. The school's thresholds are per 7 days and are
scaled to the period's length. A room is "action_needed" when its score reaches the
action threshold or any of its alerts in the period was flagged action_needed, "watch"
when the score reaches the watch threshold, otherwise "normal".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.alert import Alert
from app.models.classroom import Classroom
from app.models.school_settings import (
    DEFAULT_RISK_ACTION_SCORE,
    DEFAULT_RISK_WATCH_SCORE,
    SchoolSettings,
)
from app.models.user import User
from app.services.query_filters import parse_date_bound
from app.services.school_access import (
    SCHOOL_ACCESS_DENIED,
    assigned_classroom_ids,
    is_global_admin,
    is_room_scoped,
    resolve_school_scope,
    scope_alert_query,
)

SEVERITY_WEIGHTS = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
DEFAULT_PERIOD = timedelta(days=7)
THRESHOLD_PERIOD_DAYS = 7
LEVEL_LABELS = {"normal": "Normal", "watch": "Watch", "action_needed": "Action needed"}
DEFAULT_ZONE = "Asia/Manila"
LEVEL_ORDER = {"action_needed": 2, "watch": 1, "normal": 0}
CLASSROOM_ACCESS_DENIED = "Classroom access denied"


@dataclass
class Counts:
    low: int = 0
    medium: int = 0
    high: int = 0
    action_needed: int = 0
    acknowledged: int = 0

    @property
    def total(self) -> int:
        return self.low + self.medium + self.high

    @property
    def open(self) -> int:
        return self.total - self.acknowledged

    @property
    def score(self) -> int:
        return (
            self.high * SEVERITY_WEIGHTS["HIGH"]
            + self.medium * SEVERITY_WEIGHTS["MEDIUM"]
            + self.low * SEVERITY_WEIGHTS["LOW"]
        )

    def add(self, severity: str | None, action_needed: bool, status: str | None) -> None:
        level = (severity or "").upper()
        if level == "HIGH":
            self.high += 1
        elif level == "MEDIUM":
            self.medium += 1
        elif level == "LOW":
            self.low += 1
        else:
            return
        if action_needed:
            self.action_needed += 1
        if status and status != "active":
            self.acknowledged += 1


@dataclass
class Thresholds:
    watch: int = DEFAULT_RISK_WATCH_SCORE
    action_needed: int = DEFAULT_RISK_ACTION_SCORE

    def scaled(self, period_days: float) -> tuple[float, float]:
        factor = period_days / THRESHOLD_PERIOD_DAYS
        return round(self.watch * factor, 2), round(self.action_needed * factor, 2)


@dataclass
class Period:
    start: datetime
    end: datetime

    @property
    def length(self) -> timedelta:
        return self.end - self.start

    @property
    def days(self) -> float:
        return round(self.length.total_seconds() / 86400, 2)

    def previous(self) -> Period:
        return Period(self.start - self.length, self.start)


async def analytics_zone(db: AsyncSession, school_id: UUID | None) -> ZoneInfo:
    """The time zone that days, weeks and months follow: the school's stored time zone,
    else Asia/Manila (also for a super admin looking across all schools)."""
    name = None
    if school_id is not None:
        name = await db.scalar(
            select(SchoolSettings.timezone).where(SchoolSettings.school_id == school_id)
        )
    try:
        return ZoneInfo(name or DEFAULT_ZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_ZONE)


def resolve_period(from_: str | None, to: str | None, tz: tzinfo, default=DEFAULT_PERIOD) -> Period:
    """`from`/`to` as ISO dates or datetimes in `tz` (a bare `to` date means the end of
    that day). Missing `to` is now; missing `from` is `default` before `to`."""
    start = parse_date_bound(from_, "from", end_of_day=False, tz=tz)
    end = parse_date_bound(to, "to", end_of_day=True, tz=tz)
    if end is None:
        end = datetime.now(timezone.utc)
    if start is None:
        start = end - default
    if start >= end:
        raise HTTPException(status_code=422, detail="from must be before to")
    return Period(start.astimezone(tz), end.astimezone(tz))


def risk_level(score: int, action_needed: int, watch: float, action: float) -> str:
    if action_needed > 0 or score >= action:
        return "action_needed"
    if score >= watch:
        return "watch"
    return "normal"


def trend(score: int, previous_score: int) -> dict:
    change = score - previous_score
    return {
        "previous_score": previous_score,
        "change": change,
        "change_percent": round(change * 100 / previous_score, 1) if previous_score else None,
        "direction": "up" if change > 0 else "down" if change < 0 else "same",
    }


async def resolve_rooms(
    db: AsyncSession, user: User, school_id: UUID | None, classroom_id: UUID | None
) -> tuple[UUID | None, list[Classroom]]:
    """The school scope and the classrooms a report may cover.

    A teacher: only their assigned rooms (another room is a 403). Admins and counselors:
    their school's rooms (another school's is a 403). Super admins: the school they
    entered, or every school.
    """
    scoped_school = resolve_school_scope(user, school_id)
    if not is_global_admin(user) and scoped_school is None:
        return None, []

    if classroom_id is not None:
        room = await db.get(Classroom, classroom_id)
        if room is None:
            raise HTTPException(status_code=404, detail="Classroom not found")
        if scoped_school is not None and room.school_id != scoped_school:
            if is_global_admin(user):
                raise HTTPException(status_code=404, detail="Classroom not found")
            raise HTTPException(status_code=403, detail=SCHOOL_ACCESS_DENIED)
        if is_room_scoped(user):
            assigned = (await db.execute(assigned_classroom_ids(user))).scalars().all()
            if room.id not in set(assigned):
                raise HTTPException(status_code=403, detail=CLASSROOM_ACCESS_DENIED)
        return scoped_school, [room]

    query = select(Classroom).order_by(Classroom.name)
    if scoped_school is not None:
        query = query.where(Classroom.school_id == scoped_school)
    if is_room_scoped(user):
        query = query.where(Classroom.id.in_(assigned_classroom_ids(user)))
    return scoped_school, list((await db.execute(query)).scalars().all())


def alerts_in(query, user: User, school_id: UUID | None, classroom_id: UUID | None, period):
    """Scope an alert query to the user, one room (or all they may see) and [start, end];
    needs_review alerts excluded."""
    query = scope_alert_query(query, user, school_id).where(
        Alert.needs_review.is_(False),
        Alert.created_at >= period.start,
        Alert.created_at <= period.end,
    )
    if classroom_id is not None:
        query = query.where(Alert.classroom_id == classroom_id)
    return query


async def room_counts(
    db: AsyncSession,
    user: User,
    school_id: UUID | None,
    rooms: list[Classroom],
    period: Period,
    *,
    end_exclusive: bool = False,
) -> dict[UUID, Counts]:
    query = select(Alert.classroom_id, Alert.severity, Alert.action_needed, Alert.status)
    query = scope_alert_query(query, user, school_id).where(
        Alert.needs_review.is_(False),
        Alert.created_at >= period.start,
        Alert.created_at < period.end if end_exclusive else Alert.created_at <= period.end,
        Alert.classroom_id.in_([room.id for room in rooms]),
    )
    counts: dict[UUID, Counts] = {room.id: Counts() for room in rooms}
    for classroom_id, severity, action_needed, status in (await db.execute(query)).all():
        counts[classroom_id].add(severity, bool(action_needed), status)
    return counts


async def school_thresholds(db: AsyncSession, school_ids) -> dict[UUID, Thresholds]:
    ids = list(set(school_ids))
    result: dict[UUID, Thresholds] = {school: Thresholds() for school in ids}
    if ids:
        rows = await db.execute(select(SchoolSettings).where(SchoolSettings.school_id.in_(ids)))
        for row in rows.scalars():
            result[row.school_id] = Thresholds(row.risk_watch_score, row.risk_action_score)
    return result


@dataclass
class RoomRisk:
    room: Classroom
    counts: Counts
    previous: Counts
    thresholds: Thresholds
    period_days: float
    level: str = field(init=False)

    def __post_init__(self):
        watch, action = self.thresholds.scaled(self.period_days)
        self.level = risk_level(self.counts.score, self.counts.action_needed, watch, action)

    def as_dict(self) -> dict:
        watch, action = self.thresholds.scaled(self.period_days)
        return {
            "classroom_id": self.room.id,
            "classroom_name": self.room.name,
            "school_id": self.room.school_id,
            "low": self.counts.low,
            "medium": self.counts.medium,
            "high": self.counts.high,
            "total": self.counts.total,
            "action_needed": self.counts.action_needed,
            "acknowledged": self.counts.acknowledged,
            "open": self.counts.open,
            "score": self.counts.score,
            "level": self.level,
            "level_label": LEVEL_LABELS[self.level],
            "watch_threshold": watch,
            "action_threshold": action,
            "trend": trend(self.counts.score, self.previous.score),
        }


def rank_key(item: RoomRisk):
    return (-LEVEL_ORDER[item.level], -item.counts.score, item.room.name)


async def compute_room_risk(
    db: AsyncSession,
    user: User,
    school_id: UUID | None,
    rooms: list[Classroom],
    period: Period,
) -> list[RoomRisk]:
    """Risk per room, riskiest first. Inactive rooms with no alerts in either period are
    left out."""
    current = await room_counts(db, user, school_id, rooms, period)
    previous = await room_counts(db, user, school_id, rooms, period.previous(), end_exclusive=True)
    thresholds = await school_thresholds(db, (room.school_id for room in rooms))
    items = [
        RoomRisk(room, current[room.id], previous[room.id], thresholds[room.school_id], period.days)
        for room in rooms
        if room.is_active or current[room.id].total or previous[room.id].total
    ]
    return sorted(items, key=rank_key)
