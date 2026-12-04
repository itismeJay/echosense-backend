"""Report summaries (C5): totals, risk, top words, categories and a trend over a period.

Only counts and detected words are reported: no student names, no transcripts.
Dates are UTC days, like the other analytics.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.alert import Alert
from app.models.school import School
from app.models.user import User
from app.schemas.report import ReportSummary, ReportTotals, TrendBucket
from app.services.query_filters import parse_date_bound
from app.services.room_risk import (
    LEVEL_LABELS,
    LEVEL_ORDER,
    Counts,
    Period,
    alerts_in,
    compute_room_risk,
    resolve_rooms,
    trend,
)
from app.services.school_access import is_room_scoped
from app.services.word_counts import count_categories, count_words

ReportPeriod = Literal["daily", "weekly", "monthly", "custom"]
MAX_CUSTOM_DAYS = 366
TOP_WORDS = 10


def _day_bounds(first: date, last: date) -> Period:
    return Period(
        datetime.combine(first, time.min, tzinfo=timezone.utc),
        datetime.combine(last, time.max, tzinfo=timezone.utc),
    )


def resolve_report_period(
    kind: ReportPeriod, from_: str | None, to: str | None, today: date | None = None
) -> Period:
    """daily: one day; weekly: the Monday-Sunday week; monthly: the calendar month. Each
    contains the reference date (`from`, else `to`, else today). custom: `from` to `to`."""
    start = parse_date_bound(from_, "from", end_of_day=False)
    end = parse_date_bound(to, "to", end_of_day=True)
    if kind == "custom":
        if start is None or end is None:
            raise HTTPException(status_code=422, detail="custom period needs from and to")
        if start >= end:
            raise HTTPException(status_code=422, detail="from must be before to")
        if end - start > timedelta(days=MAX_CUSTOM_DAYS):
            raise HTTPException(
                status_code=422, detail=f"custom period is at most {MAX_CUSTOM_DAYS} days"
            )
        return Period(start, end)

    ref = (
        start.date() if start else end.date() if end else today or datetime.now(timezone.utc).date()
    )
    if kind == "daily":
        return _day_bounds(ref, ref)
    if kind == "weekly":
        monday = ref - timedelta(days=ref.weekday())
        return _day_bounds(monday, monday + timedelta(days=6))
    first = ref.replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    return _day_bounds(first, next_month - timedelta(days=1))


def date_range_label(first: date, last: date) -> str:
    """Nov 22, 2026 / Nov 1-30, 2026 / Oct 28 - Nov 3, 2026 / Dec 29, 2026 - Jan 4, 2027"""
    if first == last:
        return f"{first:%b} {first.day}, {first.year}"
    if first.year != last.year:
        return f"{first:%b} {first.day}, {first.year} - {last:%b} {last.day}, {last.year}"
    if first.month != last.month:
        return f"{first:%b} {first.day} - {last:%b} {last.day}, {last.year}"
    return f"{first:%b} {first.day}-{last.day}, {last.year}"


def summary_line(counts: Counts) -> str:
    return f"{counts.high} HIGH, {counts.medium} MEDIUM, {counts.low} LOW"


def _buckets(period: Period, granularity: str) -> list[Period]:
    step = timedelta(days=1 if granularity == "day" else 7)
    start = datetime.combine(period.start.date(), time.min, tzinfo=timezone.utc)
    buckets = []
    while start <= period.end:
        bucket_end = min(start + step - timedelta(microseconds=1), period.end)
        buckets.append(Period(max(start, period.start), bucket_end))
        start += step
    return buckets


def trend_rows(alerts, period: Period, granularity: str) -> list[TrendBucket]:
    rows = []
    buckets = _buckets(period, granularity)
    counts = [Counts() for _ in buckets]
    for alert in alerts:
        created = alert.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        for index, bucket in enumerate(buckets):
            if bucket.start <= created <= bucket.end:
                counts[index].add(alert.severity, False, None)
                break
    for bucket, count in zip(buckets, counts):
        first, last = bucket.start.date(), bucket.end.date()
        label = date_range_label(first, last)
        rows.append(
            TrendBucket(
                label=label,
                start=first,
                end=last,
                low=count.low,
                medium=count.medium,
                high=count.high,
                total=count.total,
                score=count.score,
            )
        )
    return rows


async def build_summary(
    db: AsyncSession,
    user: User,
    *,
    school_id: UUID | None,
    classroom_id: UUID | None,
    period_kind: ReportPeriod,
    from_: str | None,
    to: str | None,
) -> ReportSummary:
    from app.routers.alerts import alert_load_options

    period = resolve_report_period(period_kind, from_, to)
    scoped_school, rooms = await resolve_rooms(db, user, school_id, classroom_id)
    audience = "teacher" if is_room_scoped(user) else "school"

    query = alerts_in(
        select(Alert).options(*alert_load_options()), user, school_id, classroom_id, period
    )
    if audience == "teacher" or classroom_id is not None:
        query = query.where(Alert.classroom_id.in_([room.id for room in rooms]))
    alerts = (await db.execute(query)).scalars().unique().all()

    totals = Counts()
    for alert in alerts:
        totals.add(alert.severity, bool(alert.action_needed), alert.status)

    previous_query = alerts_in(
        select(Alert.severity), user, school_id, classroom_id, period.previous()
    ).where(Alert.created_at < period.start)
    if audience == "teacher" or classroom_id is not None:
        previous_query = previous_query.where(Alert.classroom_id.in_([room.id for room in rooms]))
    previous = Counts()
    for (severity,) in (await db.execute(previous_query)).all():
        previous.add(severity, False, None)

    risks = await compute_room_risk(db, user, school_id, rooms, period)
    level = max((item.level for item in risks), key=LEVEL_ORDER.get, default="normal")
    rooms_by_level = {key: sum(1 for item in risks if item.level == key) for key in LEVEL_ORDER}

    if classroom_id is not None or (audience == "teacher" and len(rooms) == 1):
        scope_label = rooms[0].name if rooms else "No classroom"
        scope = "room"
    elif audience == "teacher":
        scope_label = ", ".join(room.name for room in rooms) or "No classroom"
        scope = "rooms"
    else:
        school = await db.get(School, scoped_school) if scoped_school else None
        scope_label = f"{school.name} (all classrooms)" if school else "All schools"
        scope = "school"

    first, last = period.start.date(), period.end.date()
    granularity = "week" if period_kind == "monthly" or (last - first).days > 31 else "day"
    per_room = [item.as_dict() for item in risks]
    show_rooms = audience == "school" or len(rooms) > 1

    return ReportSummary(
        title=f"EchoSense Report: {scope_label}, {date_range_label(first, last)}",
        summary_line=summary_line(totals),
        audience=audience,
        scope=scope,
        scope_label=scope_label,
        school_id=scoped_school,
        classroom_ids=[room.id for room in rooms],
        classroom_names=[room.name for room in rooms],
        period=period_kind,
        from_=period.start,
        to=period.end,
        date_range_label=date_range_label(first, last),
        totals=ReportTotals(
            low=totals.low,
            medium=totals.medium,
            high=totals.high,
            total=totals.total,
            action_needed=totals.action_needed,
            acknowledged=totals.acknowledged,
            open=totals.open,
            score=totals.score,
            risk_level=level,
            risk_level_label=LEVEL_LABELS[level],
            trend=trend(totals.score, previous.score),
        ),
        rooms_by_level=rooms_by_level,
        top_words=count_words(alerts)[:TOP_WORDS],
        categories=count_categories(alerts),
        trend_granularity=granularity,
        trend=trend_rows(alerts, period, granularity),
        per_room=per_room if show_rooms else None,
        generated_by=user.email,
        generated_at=datetime.now(timezone.utc),
    )
