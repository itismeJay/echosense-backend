import csv
import io
import math
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Annotated, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.audit_log import AuditLog
from app.models.user import User
from app.routers.auth import require_admin
from app.schemas.audit_log import AuditLogPage
from app.services.audit import (
    AuditAction,
    AuditResource,
    AuditStatus,
    record_audit_event,
)
from app.services.query_filters import escape_like
from app.services.school_access import is_global_admin, resolve_school_scope

router = APIRouter(prefix="/audit-logs", tags=["Audit Logs"])

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
MAX_EXPORT_ROWS = 10_000

# Plain-language CSV headers, in column order.
CSV_HEADERS = [
    "Date and time",
    "Done by (email)",
    "Role",
    "Action",
    "Affected item",
    "Affected item ID",
    "Affected item name",
    "Result",
    "Details",
    "IP address",
    "Browser or app",
    "Request ID",
]


@dataclass(frozen=True)
class AuditLogFilters:
    search: Optional[str]
    done_by_email: Optional[str]
    done_by_role: Optional[str]
    action_done: Optional[str]
    affected_item_type: Optional[str]
    result: Optional[str]
    date_from: Optional[datetime]
    date_to: Optional[datetime]
    sort_order: str


def _parse_date_bound(
    value: Optional[str],
    field_name: str,
    *,
    end_of_day: bool,
) -> Optional[datetime]:
    if value is None:
        return None

    raw = value.strip()
    if not raw:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be a valid ISO-8601 date or datetime",
        )

    try:
        if "T" not in raw and " " not in raw:
            parsed_date = date.fromisoformat(raw)
            return datetime.combine(
                parsed_date,
                time.max if end_of_day else time.min,
                tzinfo=timezone.utc,
            )

        parsed_datetime = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed_datetime.tzinfo is None:
            parsed_datetime = parsed_datetime.replace(tzinfo=timezone.utc)
        return parsed_datetime.astimezone(timezone.utc)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be a valid ISO-8601 date or datetime",
        ) from exc


async def get_audit_log_filters(
    search: Annotated[Optional[str], Query(max_length=200)] = None,
    done_by_email: Annotated[Optional[str], Query(max_length=320)] = None,
    done_by_role: Annotated[Optional[str], Query(max_length=50)] = None,
    action_done: Annotated[Optional[str], Query(max_length=100)] = None,
    affected_item_type: Annotated[Optional[str], Query(max_length=100)] = None,
    result: Annotated[Optional[AuditStatus], Query()] = None,
    date_from: Annotated[Optional[str], Query()] = None,
    date_to: Annotated[Optional[str], Query()] = None,
    sort_order: Annotated[str, Query(pattern="^(asc|desc)$")] = "desc",
) -> AuditLogFilters:
    parsed_from = _parse_date_bound(date_from, "date_from", end_of_day=False)
    parsed_to = _parse_date_bound(date_to, "date_to", end_of_day=True)
    if parsed_from and parsed_to and parsed_from > parsed_to:
        raise HTTPException(
            status_code=422,
            detail="date_from must not be after date_to",
        )

    return AuditLogFilters(
        search=search.strip() if search else None,
        done_by_email=done_by_email.strip() if done_by_email else None,
        done_by_role=done_by_role.strip() if done_by_role else None,
        action_done=action_done.strip() if action_done else None,
        affected_item_type=affected_item_type.strip() if affected_item_type else None,
        result=result.value if result else None,
        date_from=parsed_from,
        date_to=parsed_to,
        sort_order=sort_order,
    )


def _conditions(
    filters: AuditLogFilters, current_user: User | None = None, school_id: UUID | None = None
):
    conditions = []
    if current_user is not None and is_global_admin(current_user) and school_id is not None:
        conditions.append(AuditLog.school_id == school_id)
    if current_user is not None and not is_global_admin(current_user):
        conditions.append(
            AuditLog.school_id == current_user.school_id
            if current_user.school_id is not None
            else false()
        )
    if filters.search:
        term = f"%{escape_like(filters.search)}%"
        conditions.append(
            or_(
                AuditLog.done_by_email.ilike(term, escape="\\"),
                AuditLog.action_done.ilike(term, escape="\\"),
                AuditLog.affected_item_type.ilike(term, escape="\\"),
                AuditLog.affected_item_name.ilike(term, escape="\\"),
                AuditLog.details.ilike(term, escape="\\"),
            )
        )
    if filters.done_by_email:
        conditions.append(func.lower(AuditLog.done_by_email) == filters.done_by_email.lower())
    if filters.done_by_role:
        conditions.append(func.lower(AuditLog.done_by_role) == filters.done_by_role.lower())
    if filters.action_done:
        conditions.append(func.upper(AuditLog.action_done) == filters.action_done.upper())
    if filters.affected_item_type:
        conditions.append(
            func.lower(AuditLog.affected_item_type) == filters.affected_item_type.lower()
        )
    if filters.result:
        conditions.append(AuditLog.result == filters.result)
    if filters.date_from:
        conditions.append(AuditLog.done_at >= filters.date_from)
    if filters.date_to:
        conditions.append(AuditLog.done_at <= filters.date_to)
    return conditions


def _ordered_query(
    filters: AuditLogFilters, current_user: User | None = None, school_id: UUID | None = None
):
    done_at = (
        AuditLog.done_at.asc().nullslast()
        if filters.sort_order == "asc"
        else AuditLog.done_at.desc().nullslast()
    )
    identifier = AuditLog.id.asc() if filters.sort_order == "asc" else AuditLog.id.desc()
    return (
        select(AuditLog)
        .where(*_conditions(filters, current_user, school_id))
        .order_by(done_at, identifier)
    )


@router.get("/", response_model=AuditLogPage, include_in_schema=False)
@router.get("", response_model=AuditLogPage)
async def get_audit_logs(
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    filters: AuditLogFilters = Depends(get_audit_log_filters),
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    resolve_school_scope(current_user, school_id)
    conditions = _conditions(filters, current_user, school_id)
    total_result = await db.execute(select(func.count(AuditLog.id)).where(*conditions))
    total = int(total_result.scalar_one())

    result = await db.execute(
        _ordered_query(filters, current_user, school_id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = result.scalars().all()
    return AuditLogPage(
        items=items,
        page=page,
        page_size=page_size,
        total=total,
        total_pages=math.ceil(total / page_size) if total else 0,
    )


def _utc_csv_value(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _csv_safe(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return f"'{text}"
    return text


@router.get("/export")
async def export_audit_logs(
    request: Request,
    filters: AuditLogFilters = Depends(get_audit_log_filters),
    school_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    resolve_school_scope(current_user, school_id)
    conditions = _conditions(filters, current_user, school_id)
    total_result = await db.execute(select(func.count(AuditLog.id)).where(*conditions))
    total = int(total_result.scalar_one())
    if total > MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Export exceeds the maximum of {MAX_EXPORT_ROWS} records; "
                "narrow the filters and try again"
            ),
        )

    # The count is checked first for a clear error, and the query has its own
    # hard ceiling so concurrent inserts cannot bypass the export limit.
    result = await db.execute(
        _ordered_query(filters, current_user, school_id).limit(MAX_EXPORT_ROWS + 1)
    )
    records = result.scalars().all()
    if len(records) > MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Export exceeds the maximum of {MAX_EXPORT_ROWS} records; "
                "narrow the filters and try again"
            ),
        )

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(CSV_HEADERS)
    for record in records:
        writer.writerow(
            [
                _utc_csv_value(record.done_at),
                _csv_safe(record.done_by_email),
                _csv_safe(record.done_by_role),
                _csv_safe(record.action_done),
                _csv_safe(record.affected_item_type),
                _csv_safe(record.affected_item_id),
                _csv_safe(record.affected_item_name),
                _csv_safe(record.result),
                _csv_safe(record.details),
                _csv_safe(record.ip_address),
                _csv_safe(record.browser_or_app),
                _csv_safe(record.request_id),
            ]
        )

    await record_audit_event(
        db,
        request,
        AuditAction.EXPORT_AUDIT_LOGS,
        AuditResource.AUDIT_LOG,
        AuditStatus.SUCCESS,
        actor=current_user,
        description="Administrator exported audit logs.",
        metadata={"exported_rows": total},
    )
    await db.commit()

    filename = f"echosense-audit-logs-{datetime.now(timezone.utc):%Y%m%d}-UTC.csv"
    return Response(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
