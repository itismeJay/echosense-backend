from uuid import UUID

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import Date, cast, false, func, select
from typing import List
from app.database import get_db
from app.models.report import Report
from app.models.alert import Alert
from app.models.user import User
from app.schemas.alert import ALERT_REVIEW_OUTCOMES
from app.schemas.report import ReportCreate, ReportOut, ReportSummary
from app.routers.auth import require_admin_or_counselor, require_alert_reviewer
from app.services.report_export import report_filename, to_pdf, to_xlsx
from app.services.report_summary import ReportPeriod, build_summary
from app.services.audit import (
    AuditAction,
    AuditResource,
    AuditStatus,
    record_audit_event,
)
from app.services.school_access import (
    is_global_admin,
    resolve_school_scope,
    scope_alert_query,
)

router = APIRouter(prefix="/reports", tags=["Reports"])


@router.get("", response_model=List[ReportOut], include_in_schema=False)
@router.get("/", response_model=List[ReportOut])
async def get_reports(
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin_or_counselor),
):
    query = select(Report).order_by(Report.generated_at.desc())
    scoped = resolve_school_scope(current_user, school_id)
    if scoped is not None:
        query = query.where(Report.school_id == scoped)
    elif not is_global_admin(current_user):
        query = query.where(false())
    result = await db.execute(query)
    return result.scalars().all()


@router.post("", response_model=ReportOut, status_code=201, include_in_schema=False)
@router.post("/", response_model=ReportOut, status_code=201)
async def generate_report(
    request: Request,
    body: ReportCreate,
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin_or_counselor),
):
    # A super admin inside a school reports on that school; without one, on all schools.
    report_school_id = resolve_school_scope(current_user, school_id)
    count_result = await db.execute(
        scope_alert_query(select(func.count(Alert.id)), current_user, school_id).where(
            cast(Alert.created_at, Date) >= body.date_from,
            cast(Alert.created_at, Date) <= body.date_to,
        )
    )
    total = count_result.scalar() or 0
    outcome_result = await db.execute(
        scope_alert_query(
            select(Alert.review_outcome, func.count(Alert.id)), current_user, school_id
        )
        .where(
            cast(Alert.created_at, Date) >= body.date_from,
            cast(Alert.created_at, Date) <= body.date_to,
        )
        .group_by(Alert.review_outcome)
    )
    outcome_counts = {outcome: 0 for outcome in ALERT_REVIEW_OUTCOMES}
    outcome_counts["not_set"] = 0
    for outcome, count in outcome_result.all():
        outcome_counts[outcome if outcome in outcome_counts else "not_set"] += count

    report = Report(
        generated_by=current_user.id,
        generated_by_email=current_user.email,
        school_id=report_school_id,
        date_from=body.date_from,
        date_to=body.date_to,
        total_incidents=total,
        outcome_counts=outcome_counts,
    )
    db.add(report)
    await db.flush()
    await record_audit_event(
        db,
        request,
        AuditAction.GENERATE_REPORT,
        AuditResource.REPORT,
        AuditStatus.SUCCESS,
        actor=current_user,
        resource_id=report.report_id,
        target=f"{body.date_from.isoformat()} to {body.date_to.isoformat()}",
        description="User generated an unverified alert summary report.",
        metadata={
            "date_from": body.date_from,
            "date_to": body.date_to,
            "total_incidents": total,
            "outcome_counts": outcome_counts,
        },
        school_id=report_school_id,
    )
    await db.commit()
    await db.refresh(report)
    return report


@router.get("/summary", response_model=ReportSummary)
async def get_report_summary(
    school_id: UUID | None = None,
    classroom_id: UUID | None = None,
    period: ReportPeriod = "weekly",
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_alert_reviewer),
):
    """A report's content. Teachers: their own room(s). Admins/counselors: the whole
    school plus one row per room, riskiest first. Counts and detected words only."""
    return await build_summary(
        db,
        current_user,
        school_id=school_id,
        classroom_id=classroom_id,
        period_kind=period,
        from_=from_,
        to=to,
    )


EXPORT_TYPES = {
    "pdf": "application/pdf",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


@router.get("/export")
async def export_report(
    request: Request,
    school_id: UUID | None = None,
    classroom_id: UUID | None = None,
    period: ReportPeriod = "weekly",
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    format: Literal["pdf", "xlsx"] = "pdf",
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_alert_reviewer),
):
    """The same report as a file: print-friendly A4 PDF or an Excel workbook."""
    summary = await build_summary(
        db,
        current_user,
        school_id=school_id,
        classroom_id=classroom_id,
        period_kind=period,
        from_=from_,
        to=to,
    )
    content = to_pdf(summary) if format == "pdf" else to_xlsx(summary)
    filename = report_filename(summary, format)
    await record_audit_event(
        db,
        request,
        AuditAction.GENERATE_REPORT,
        AuditResource.REPORT,
        AuditStatus.SUCCESS,
        actor=current_user,
        target=summary.title,
        description=f"User exported a {format.upper()} report.",
        metadata={
            "format": format,
            "period": period,
            "from": summary.from_.isoformat(),
            "to": summary.to.isoformat(),
            "classroom_ids": [str(room) for room in summary.classroom_ids],
            "total": summary.totals.total,
        },
        school_id=summary.school_id,
    )
    await db.commit()
    return Response(
        content=content,
        media_type=EXPORT_TYPES[format],
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
