from datetime import date, datetime, time, timezone, tzinfo
from typing import Optional

from fastapi import HTTPException


def escape_like(value: str) -> str:
    """Escape LIKE wildcards so user input matches literally (use with escape="\\")."""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def parse_date_bound(
    value: Optional[str],
    field_name: str,
    *,
    end_of_day: bool,
    tz: tzinfo = timezone.utc,
) -> Optional[datetime]:
    """Parse an ISO date or datetime query value to an aware UTC datetime.

    A bare date means the start of that day in ``tz``, or its end when ``end_of_day``; a
    datetime without an offset is read in ``tz`` too.
    """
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
                tzinfo=tz,
            ).astimezone(timezone.utc)

        parsed_datetime = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed_datetime.tzinfo is None:
            parsed_datetime = parsed_datetime.replace(tzinfo=tz)
        return parsed_datetime.astimezone(timezone.utc)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be a valid ISO-8601 date or datetime",
        ) from exc
