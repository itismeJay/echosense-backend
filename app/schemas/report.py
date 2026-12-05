from datetime import date, datetime
from typing import Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.alert import RiskTrend, RoomRiskItem, WordCount


class ReportCreate(BaseModel):
    date_from: date
    date_to: date


class ReportOut(BaseModel):
    report_id: int
    generated_by: Optional[int] = None
    generated_by_email: Optional[str] = None
    date_from: date
    date_to: date
    total_incidents: int
    # Alerts in range per review outcome, plus "not_set"; null for reports made before 0021.
    outcome_counts: Optional[Dict[str, int]] = None
    generated_at: datetime

    class Config:
        from_attributes = True


class TrendBucket(BaseModel):
    label: str
    start: date
    end: date
    low: int
    medium: int
    high: int
    total: int
    score: int


class ReportTotals(BaseModel):
    low: int
    medium: int
    high: int
    total: int
    action_needed: int
    acknowledged: int
    open: int
    score: int
    risk_level: Literal["normal", "watch", "action_needed"]
    risk_level_label: str
    trend: RiskTrend


class ReviewResults(BaseModel):
    """Teacher review outcomes of the period's alerts. false_alert_rate =
    (false_alert + misheard) / reviewed, a 0-1 fraction; null when nothing was reviewed."""

    confirmed: int
    false_alert: int
    joking: int
    misheard: int
    not_reviewed: int
    reviewed: int
    false_alert_rate: Optional[float] = None


class ReportSummary(BaseModel):
    """A report's content. Counts and detected words only: no names, no transcripts."""

    title: str
    summary_line: str
    audience: Literal["teacher", "school"]
    scope: Literal["room", "rooms", "school"]
    scope_label: str
    school_id: Optional[UUID] = None
    classroom_ids: List[UUID]
    classroom_names: List[str]
    period: Literal["daily", "weekly", "monthly", "custom"]
    from_: datetime = Field(serialization_alias="from")
    to: datetime
    date_range_label: str
    timezone: str
    totals: ReportTotals
    review_results: ReviewResults
    rooms_by_level: Dict[str, int]
    top_words: List[WordCount]
    categories: Dict[str, int]
    trend_granularity: Literal["day", "week"]
    trend: List[TrendBucket]
    # One row per room, riskiest first: counselors/admins always, teachers with 2+ rooms.
    per_room: Optional[List[RoomRiskItem]] = None
    generated_by: str
    generated_at: datetime
