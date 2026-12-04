import asyncio
import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from enum import Enum
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from app.database import get_db
from app.models.alert import Alert, AlertMatchedTerm
from app.models.edge_device import EdgeDevice
from app.models.school_settings import SchoolTerm
from app.models.slur import SlurEntry
from app.schemas.alert import (
    AlertCreate,
    AlertResponse,
    AlertReviewRequest,
    AlertReviewStatus,
    AlertAnalyticsResponse,
    AlertSummaryResponse,
    PeriodStats,
    RiskThresholdsOut,
    RoomRiskResponse,
    TopWord,
    TopWordsResponse,
    WordCount,
    normalize_term,
)
from app.notifications.push import send_expo_pushes
from app.routers.auth import require_alert_reviewer
from app.services.query_filters import parse_date_bound
from app.services.room_risk import (
    SEVERITY_WEIGHTS,
    compute_room_risk,
    resolve_period,
    resolve_rooms,
    school_thresholds,
)
from app.services.notification_recipients import resolve_notification_recipients
from app.services.device_auth import authenticate_edge_device
from app.services.audit import (
    AuditAction,
    AuditResource,
    AuditStatus,
    record_audit_event,
)
from app.services.school_access import scope_alert_query
from app.services.school_settings import (
    NEEDS_REVIEW,
    SEVERITY_PUSH_DISABLED,
    decide_push,
    get_school_settings,
)
from typing import List, Optional
from sqlalchemy.orm import selectinload

from app.config import settings
from app.languages import LanguageCode

router = APIRouter(prefix="/alerts", tags=["Alerts"])
logger = logging.getLogger(__name__)

FINGERPRINT_EXCLUDED_FIELDS = frozenset({"location"})


def hydrate_alert(alert: Alert) -> Alert:
    """Decode JSON-string columns back into Python lists for the response model."""
    alert.detected_words = json.loads(alert.detected_words or "[]")
    alert.waveform_snapshot = json.loads(alert.waveform_snapshot or "[]")
    alert.categories = json.loads(alert.categories or "[]")
    alert.hard_hits = json.loads(alert.hard_hits or "[]")
    alert.soft_hits = json.loads(alert.soft_hits or "[]")
    return alert


def alert_load_options():
    return (
        selectinload(Alert.matched_terms).joinedload(AlertMatchedTerm.dictionary_term),
        selectinload(Alert.matched_terms).joinedload(AlertMatchedTerm.school_term),
        selectinload(Alert.edge_device),
    )


@dataclass(frozen=True)
class ResolvedTerm:
    source: str
    matched_text: str
    match_type: str
    dictionary_term: SlurEntry | None = None
    school_term: SchoolTerm | None = None
    reported_language: str | None = None


async def resolve_matched_terms(
    requested_terms,
    db: AsyncSession,
    school_id: UUID | None = None,
) -> list[ResolvedTerm]:
    """Link each matched term to the global dictionary or the school's words.

    Never raises: a term neither list holds is stored as "unlisted" text, because an
    authenticated device's real alert must not be lost over a dictionary gap. Repeated
    terms are merged. A term_id whose text disagrees with the request falls back to the
    text, so the stored evidence is always what the device actually heard.
    """

    if not requested_terms:
        return []

    result = await db.execute(select(SlurEntry))
    dictionary_entries = list(result.scalars().all())
    entries_by_id = {entry.term_id: entry for entry in dictionary_entries}
    entries_by_text: dict[str, SlurEntry] = {}
    for entry in sorted(dictionary_entries, key=lambda item: item.term_id):
        entries_by_text.setdefault(normalize_term(entry.slur_text), entry)

    school_by_id: dict[int, SchoolTerm] = {}
    school_by_text: dict[str, SchoolTerm] = {}
    if school_id is not None:
        school_result = await db.execute(
            select(SchoolTerm).where(SchoolTerm.school_id == school_id).order_by(SchoolTerm.id)
        )
        for school_term in school_result.scalars().all():
            school_by_id[school_term.id] = school_term
            school_by_text.setdefault(normalize_term(school_term.term_text), school_term)

    resolved: list[ResolvedTerm] = []
    seen: set[tuple[str, object]] = set()
    for requested in requested_terms:
        text = (requested.term or "").strip() or None
        normalized = normalize_term(text) if text else None
        entry: SlurEntry | None = None
        school_term: SchoolTerm | None = None

        if requested.term_id is not None:
            if requested.source == "school":
                school_term = school_by_id.get(requested.term_id)
                if school_term is not None and normalized not in (
                    None,
                    normalize_term(school_term.term_text),
                ):
                    school_term = None
            else:
                entry = entries_by_id.get(requested.term_id)
                if entry is not None and normalized not in (
                    None,
                    normalize_term(entry.slur_text),
                ):
                    entry = None
        if entry is None and school_term is None and normalized:
            entry = entries_by_text.get(normalized)
            if entry is None:
                school_term = school_by_text.get(normalized)

        if entry is not None:
            key: tuple[str, object] = ("global", entry.term_id)
            item = ResolvedTerm(
                "global", (text or entry.slur_text)[:100], requested.match_type, entry
            )
        elif school_term is not None:
            key = ("school", school_term.id)
            item = ResolvedTerm(
                "school",
                (text or school_term.term_text)[:100],
                requested.match_type,
                school_term=school_term,
                # Kept on the row, so the evidence survives the school deleting the word.
                reported_language=school_term.language,
            )
        else:
            text = text or f"unknown term #{requested.term_id}"
            key = ("unlisted", normalize_term(text))
            item = ResolvedTerm(
                "unlisted",
                text[:100],
                requested.match_type,
                reported_language=(
                    requested.language.value if requested.language is not None else None
                ),
            )
        if key in seen:
            continue
        seen.add(key)
        resolved.append(item)

    return resolved


async def get_alert_by_event_id(event_id, db: AsyncSession) -> Alert | None:
    result = await db.execute(
        select(Alert).where(Alert.event_id == event_id).options(*alert_load_options())
    )
    return result.scalar_one_or_none()


def _canonical_fingerprint_value(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {
            str(key): _canonical_fingerprint_value(nested)
            for key, nested in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_fingerprint_value(item) for item in value]
    return value


def alert_request_fingerprint(alert: AlertCreate) -> str:
    """Hash every canonical request field except untrusted legacy location."""

    payload = alert.model_dump(mode="python", exclude=FINGERPRINT_EXCLUDED_FIELDS)
    if not payload.get("needs_review"):
        # Keep fingerprints of requests sent before the field existed unchanged.
        payload.pop("needs_review", None)
    if not payload.get("action_needed") or alert._action_needed_from_marker:
        # Same for action_needed, including when it was only read from supporting_evidence.
        payload.pop("action_needed", None)
        payload.pop("action_needed_reason", None)
    canonical = _canonical_fingerprint_value(payload)
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_duplicate_alert(
    existing_alert: Alert,
    edge_device: EdgeDevice,
    request_fingerprint: str,
) -> None:
    if (
        existing_alert.edge_device_id is not None
        and existing_alert.edge_device_id != edge_device.id
    ):
        raise HTTPException(status_code=409, detail="Event identifier conflict")
    if existing_alert.request_fingerprint != request_fingerprint:
        raise HTTPException(status_code=409, detail="Event payload conflict")


def validate_idempotency_key(idempotency_key: str | None, event_id: UUID) -> None:
    if idempotency_key is None or not idempotency_key.strip():
        raise HTTPException(status_code=422, detail="Idempotency-Key header is required")
    try:
        header_event_id = UUID(idempotency_key.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Idempotency-Key must be a UUID") from exc
    if header_event_id != event_id:
        raise HTTPException(
            status_code=422,
            detail="Idempotency-Key must match event_id",
        )


def legacy_confidence_value(alert: AlertCreate) -> float:
    if alert.confidence is not None:
        return alert.confidence
    occurrence_confidences = [
        occurrence.get("confidence")
        for occurrence in alert.monitored_word_occurrences
        if isinstance(occurrence.get("confidence"), (int, float))
        and not isinstance(occurrence.get("confidence"), bool)
    ]
    if occurrence_confidences:
        return float(max(occurrence_confidences))
    if alert.yamnet_score is not None:
        return alert.yamnet_score
    return 0.0


@router.post("", response_model=AlertResponse, include_in_schema=False)
@router.post("/", response_model=AlertResponse)
async def create_alert(
    alert: AlertCreate,
    db: AsyncSession = Depends(get_db),
    edge_device: EdgeDevice = Depends(authenticate_edge_device),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    validate_idempotency_key(idempotency_key, alert.event_id)
    if (
        alert.device_identifier is not None
        and alert.device_identifier.strip() != edge_device.device_code
    ):
        raise HTTPException(
            status_code=422, detail="device_identifier must match authenticated device"
        )
    if alert.device_source is not None:
        for identity_key in ("device_identifier", "device_code"):
            reported_identity = alert.device_source.get(identity_key)
            if (
                reported_identity is not None
                and str(reported_identity).strip() != edge_device.device_code
            ):
                raise HTTPException(
                    status_code=422,
                    detail=f"device_source.{identity_key} must match authenticated device",
                )
    if alert.test_mode and not settings.ECHOSENSE_ALLOW_TEST_ALERTS:
        raise HTTPException(status_code=403, detail="Synthetic alert ingestion is disabled")

    request_fingerprint = alert_request_fingerprint(alert)
    existing_alert = await get_alert_by_event_id(alert.event_id, db)
    if existing_alert is not None:
        validate_duplicate_alert(existing_alert, edge_device, request_fingerprint)
        return hydrate_alert(existing_alert)

    classroom = edge_device.classroom
    if classroom is None:
        raise HTTPException(status_code=409, detail="Device is not assigned to a classroom")
    if not classroom.is_active or not classroom.school.is_active:
        raise HTTPException(status_code=409, detail="Device classroom is inactive")

    resolved_terms = await resolve_matched_terms(alert.matched_terms, db, classroom.school_id)
    unlisted_count = sum(1 for item in resolved_terms if item.source == "unlisted")
    if unlisted_count:
        # Only counts and the device code: never the words or the transcript.
        logger.warning(
            "Alert %s from device %s stored with %d unlisted matched term(s)",
            alert.event_id,
            edge_device.device_code,
            unlisted_count,
        )
    duration = alert.duration
    if duration is None:
        duration = (alert.event_end_timestamp - alert.event_start_timestamp).total_seconds()
    new_alert = Alert(
        event_id=alert.event_id,
        schema_version=alert.schema_version,
        trigger_type=alert.trigger_type.value,
        edge_device_id=edge_device.id,
        classroom_id=classroom.id,
        school_id=classroom.school_id,
        classroom_name_snapshot=classroom.name,
        school_name_snapshot=classroom.school.name,
        severity=alert.severity.value,
        severity_reasons=alert.severity_reasons,
        review_message=alert.review_message,
        device_identifier=alert.device_identifier,
        device_source=alert.device_source,
        event_start_timestamp=alert.event_start_timestamp,
        event_end_timestamp=alert.event_end_timestamp,
        severity_evidence=(
            alert.severity_evidence.model_dump(mode="json")
            if alert.severity_evidence is not None
            else None
        ),
        monitored_terms=alert.monitored_terms,
        monitored_word_detected=alert.monitored_word_detected,
        monitored_word_occurrences=alert.monitored_word_occurrences,
        acoustic_trigger_evidence=alert.acoustic_trigger_evidence,
        detailed_acoustic_evidence=alert.detailed_acoustic_evidence,
        tone_evidence=alert.tone_evidence,
        repetition_evidence=alert.repetition_evidence,
        direct_address_evidence=alert.direct_address_evidence,
        laughter_context=alert.laughter_context,
        transcription_status=alert.transcription_status,
        processing_latency=alert.processing_latency,
        dropped_data_metrics=alert.dropped_data_metrics,
        collector_statuses=alert.collector_statuses,
        event_delivery_summary=alert.event_delivery_summary,
        extension_count=alert.extension_count,
        extension_reasons=alert.extension_reasons,
        maximum_duration_reached=alert.maximum_duration_reached,
        pre_trigger_seconds=alert.pre_trigger_seconds,
        post_trigger_seconds=alert.post_trigger_seconds,
        trigger_timestamp=alert.trigger_timestamp,
        test_mode=alert.test_mode,
        needs_review=alert.needs_review,
        action_needed=alert.action_needed,
        action_needed_reason=alert.action_needed_reason if alert.action_needed else None,
        delivery_status="stored",
        request_fingerprint=request_fingerprint,
        push_status="pending",
        confidence=legacy_confidence_value(alert),
        duration=duration,
        location=classroom.name,
        transcribed_text=alert.transcribed_text,
        detected_words=json.dumps(alert.detected_words or []),
        yamnet_class=alert.yamnet_class,
        yamnet_score=alert.yamnet_score,
        yamnet_ran=alert.yamnet_ran,
        emotion=alert.emotion,
        rms=alert.rms,
        energy_variance=alert.energy_variance,
        zero_crossing_rate=alert.zero_crossing_rate,
        peak_to_average=alert.peak_to_average,
        waveform_snapshot=json.dumps(alert.waveform_snapshot or []),
        categories=json.dumps(alert.categories or []),
        language=alert.language.value,
        language_confidence=alert.language_confidence,
        hard_hits=json.dumps(alert.hard_hits or []),
        soft_hits=json.dumps(alert.soft_hits or []),
        duration_gate=alert.duration_gate,
        required_duration=alert.required_duration,
    )
    for item in resolved_terms:
        new_alert.matched_terms.append(
            AlertMatchedTerm(
                source=item.source,
                dictionary_term=item.dictionary_term,
                school_term=item.school_term,
                reported_language=item.reported_language,
                matched_text=item.matched_text,
                match_type=item.match_type,
            )
        )
    db.add(new_alert)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_alert = await get_alert_by_event_id(alert.event_id, db)
        if existing_alert is not None:
            validate_duplicate_alert(existing_alert, edge_device, request_fingerprint)
            return hydrate_alert(existing_alert)
        raise
    result = await db.execute(
        select(Alert).where(Alert.id == new_alert.id).options(*alert_load_options())
    )
    new_alert = result.scalar_one()

    if new_alert.needs_review:
        # Possible but uncertain: saved for review on the dashboard, never pushed.
        new_alert.push_status = "skipped"
        new_alert.push_last_error = NEEDS_REVIEW
        await db.commit()
        return hydrate_alert(new_alert)

    # HIGH or action_needed: adviser and counselors. MEDIUM: adviser only. LOW: never.
    escalate = new_alert.action_needed or new_alert.severity.upper() == "HIGH"
    if not escalate and new_alert.severity.upper() == "LOW":
        new_alert.push_status = "skipped"
        new_alert.push_last_error = SEVERITY_PUSH_DISABLED
        await db.commit()
        return hydrate_alert(new_alert)

    if new_alert.school_id is not None:
        school_settings = await get_school_settings(db, new_alert.school_id)
        decision = decide_push(
            school_settings,
            # action_needed is pushed like HIGH whatever its level.
            "HIGH" if new_alert.action_needed else new_alert.severity,
            new_alert.event_start_timestamp
            or new_alert.trigger_timestamp
            or datetime.now(timezone.utc),
        )
    else:
        decision = None
    if decision is not None and not decision.send:
        # Stored and visible on the dashboard, but nobody's phone is woken for it.
        new_alert.push_status = "skipped"
        new_alert.push_last_error = decision.reason
        new_alert.outside_school_hours = decision.outside_school_hours
        await db.commit()
        return hydrate_alert(new_alert)

    recipients = await resolve_notification_recipients(
        db,
        school_id=new_alert.school_id,
        for_alert=True,
        classroom_id=new_alert.classroom_id,
        include_counselors=escalate,
    )
    if not recipients.controlled_test_mode and not recipients.tokens:
        # Old data (a room with a device but no adviser, no counselor, no phone tokens):
        # the alert stays saved and visible; the sender records it as skipped.
        logger.warning(
            "[PUSH_NO_RECIPIENT] alert_id=%s classroom_id=%s severity=%s",
            new_alert.id,
            new_alert.classroom_id,
            new_alert.severity,
        )
    if not recipients.controlled_test_mode or recipients.failure_reason is None:
        asyncio.create_task(
            send_expo_pushes(
                list(recipients.tokens),
                new_alert.id,
                new_alert.severity,
                new_alert.location,
                event_id=new_alert.event_id,
                trigger_type=new_alert.trigger_type,
                is_test=new_alert.test_mode,
                record_status=True,
            )
        )
    else:
        new_alert.push_status = "skipped"
        new_alert.push_last_error = recipients.failure_reason
        await db.commit()

    return hydrate_alert(new_alert)


def _analytics_query(current_user, school_id: UUID | None, classroom_id: UUID | None):
    """Report data on alerts the user can see: a teacher only their assigned rooms,
    admins and counselors their whole school, optionally one classroom."""
    query = scope_alert_query(select(Alert), current_user, school_id)
    if classroom_id is not None:
        query = query.where(Alert.classroom_id == classroom_id)
    return query


@router.get("/analytics/categories", response_model=AlertAnalyticsResponse)
async def get_category_analytics(
    school_id: UUID | None = None,
    classroom_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(require_alert_reviewer),
):
    result = await db.execute(_analytics_query(current_user, school_id, classroom_id))
    alerts = result.scalars().all()

    by_category: dict = {}
    by_language: dict = {}
    by_severity: dict = {}
    by_duration_gate: dict = {}
    word_counter: Counter = Counter()

    for alert in alerts:
        by_severity[alert.severity] = by_severity.get(alert.severity, 0) + 1

        if alert.language:
            by_language[alert.language] = by_language.get(alert.language, 0) + 1

        if alert.duration_gate:
            by_duration_gate[alert.duration_gate] = by_duration_gate.get(alert.duration_gate, 0) + 1

        try:
            cats = json.loads(alert.categories or "[]")
        except (json.JSONDecodeError, TypeError):
            cats = []
        for cat in cats:
            by_category[cat] = by_category.get(cat, 0) + 1

        try:
            words = json.loads(alert.detected_words or "[]")
        except (json.JSONDecodeError, TypeError):
            words = []
        word_counter.update(words)

    top_detected_words = [TopWord(word=w, count=c) for w, c in word_counter.most_common(10)]

    return AlertAnalyticsResponse(
        total_alerts=len(alerts),
        by_category=by_category,
        by_language=by_language,
        by_severity=by_severity,
        by_duration_gate=by_duration_gate,
        top_detected_words=top_detected_words,
    )


def _period_stats(alerts: list) -> PeriodStats:
    cat_counter: Counter = Counter()
    lang_counter: Counter = Counter()
    high = medium = low = 0

    for a in alerts:
        if a.severity == "HIGH":
            high += 1
        elif a.severity == "MEDIUM":
            medium += 1
        elif a.severity == "LOW":
            low += 1

        if a.language:
            lang_counter[a.language] += 1

        try:
            cats = json.loads(a.categories or "[]")
        except (json.JSONDecodeError, TypeError):
            cats = []
        cat_counter.update(cats)

    most_common_category = cat_counter.most_common(1)[0][0] if cat_counter else None
    most_common_language = lang_counter.most_common(1)[0][0] if lang_counter else None

    return PeriodStats(
        total=len(alerts),
        high=high,
        medium=medium,
        low=low,
        most_common_category=most_common_category,
        most_common_language=most_common_language,
    )


_REPEATED_LETTERS = re.compile(r"(\w)\1+")
_NOT_WORD = re.compile(r"[^\w\s]")
_SEVERITY_COLUMNS = {"LOW": "low", "MEDIUM": "medium", "HIGH": "high"}


class SeverityFilter(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


def word_group_key(text: str) -> str:
    """Group spelling variants of one word: case, punctuation and stretched letters
    ("yawaa", "YAWA!", "yawwa") all map to "yawa"."""
    return _REPEATED_LETTERS.sub(r"\1", _NOT_WORD.sub("", normalize_term(text))).strip()


def _alert_words(alert: Alert) -> list[tuple[str, str | None]]:
    """(spelling heard, dictionary form or None) for each word in an alert."""
    if alert.matched_terms:
        return [
            (
                term.matched_text,
                term.dictionary_term.slur_text
                if term.dictionary_term is not None
                else term.school_term.term_text
                if term.school_term is not None
                else None,
            )
            for term in alert.matched_terms
        ]
    try:
        words = json.loads(alert.detected_words or "[]")
    except (json.JSONDecodeError, TypeError):
        words = []
    return [(word, None) for word in words if isinstance(word, str)]


@router.get("/analytics/top-words", response_model=TopWordsResponse)
async def get_top_words(
    school_id: UUID | None = None,
    classroom_id: UUID | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    severity: SeverityFilter | None = None,
    include_review: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(require_alert_reviewer),
):
    """How many times each monitored word was detected, most frequent first.

    A word counts once per alert. Spelling variants are grouped under one word.
    needs_review alerts are left out unless include_review=true.
    """
    date_from = parse_date_bound(from_, "from", end_of_day=False)
    date_to = parse_date_bound(to, "to", end_of_day=True)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="from must not be after to")

    query = _analytics_query(current_user, school_id, classroom_id).options(*alert_load_options())
    if not include_review:
        query = query.where(Alert.needs_review.is_(False))
    if severity is not None:
        query = query.where(func.upper(Alert.severity) == severity.value)
    if date_from is not None:
        query = query.where(Alert.created_at >= date_from)
    if date_to is not None:
        query = query.where(Alert.created_at <= date_to)
    alerts = (await db.execute(query)).scalars().unique().all()

    groups: dict[str, dict] = {}
    for alert in alerts:
        level = _SEVERITY_COLUMNS.get((alert.severity or "").upper())
        seen: set[str] = set()
        for heard, dictionary_form in _alert_words(alert):
            key = word_group_key(dictionary_form or heard)
            if not key or key in seen:
                continue
            seen.add(key)
            group = groups.setdefault(
                key,
                {
                    "count": 0,
                    "low": 0,
                    "medium": 0,
                    "high": 0,
                    "spellings": Counter(),
                    "names": Counter(),
                },
            )
            group["count"] += 1
            if level:
                group[level] += 1
            group["spellings"][_NOT_WORD.sub("", normalize_term(heard)).strip()] += 1
            if dictionary_form:
                group["names"][normalize_term(dictionary_form)] += 1

    words = [
        WordCount(
            word=(group["names"] or group["spellings"]).most_common(1)[0][0],
            count=group["count"],
            low=group["low"],
            medium=group["medium"],
            high=group["high"],
            variants=sorted(group["spellings"]),
        )
        for group in groups.values()
    ]
    words.sort(key=lambda item: (-item.count, item.word))
    return TopWordsResponse(
        total_alerts=len(alerts),
        total_detections=sum(item.count for item in words),
        words=words,
    )


@router.get("/analytics/room-risk", response_model=RoomRiskResponse)
async def get_room_risk(
    school_id: UUID | None = None,
    classroom_id: UUID | None = None,
    from_: str | None = Query(None, alias="from"),
    to: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(require_alert_reviewer),
):
    """Per room: LOW/MEDIUM/HIGH counts, risk score (HIGH x3 + MEDIUM x2 + LOW x1),
    level (normal / watch / action_needed) and trend against the previous period of the
    same length. Default period: the last 7 days. needs_review alerts are left out.
    Riskiest rooms first. See docs/room_risk.md."""
    period = resolve_period(from_, to)
    scoped_school, rooms = await resolve_rooms(db, current_user, school_id, classroom_id)
    items = await compute_room_risk(db, current_user, school_id, rooms, period)
    thresholds = None
    if scoped_school is not None:
        own = (await school_thresholds(db, [scoped_school]))[scoped_school]
        thresholds = RiskThresholdsOut(watch=own.watch, action_needed=own.action_needed)
    previous = period.previous()
    return RoomRiskResponse(
        from_=period.start,
        to=period.end,
        previous_from=previous.start,
        previous_to=previous.end,
        period_days=period.days,
        weights=SEVERITY_WEIGHTS,
        thresholds=thresholds,
        rooms=[item.as_dict() for item in items],
    )


@router.get("/analytics/summary", response_model=AlertSummaryResponse)
async def get_summary_analytics(
    school_id: UUID | None = None,
    classroom_id: UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(require_alert_reviewer),
):
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=today_start.weekday())

    all_result = await db.execute(_analytics_query(current_user, school_id, classroom_id))
    all_alerts = all_result.scalars().all()

    today_alerts = [
        a
        for a in all_alerts
        if a.created_at and a.created_at.replace(tzinfo=timezone.utc) >= today_start
    ]
    week_alerts = [
        a
        for a in all_alerts
        if a.created_at and a.created_at.replace(tzinfo=timezone.utc) >= week_start
    ]

    return AlertSummaryResponse(
        today=_period_stats(today_alerts),
        this_week=_period_stats(week_alerts),
        all_time=_period_stats(all_alerts),
    )


@router.get("", response_model=List[AlertResponse], include_in_schema=False)
@router.get("/", response_model=List[AlertResponse])
async def get_alerts(
    event_id: UUID | None = None,
    classroom_id: UUID | None = None,
    school_id: UUID | None = None,
    device_id: UUID | None = None,
    severity: Optional[str] = None,
    category: Optional[str] = None,
    language: Optional[LanguageCode] = None,
    duration_gate: Optional[str] = None,
    status: AlertReviewStatus | None = None,
    needs_review: bool | None = None,
    action_needed: bool | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    skip: int = Query(default=0, ge=0),
    limit: int | None = Query(default=None, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(require_alert_reviewer),
):
    query = scope_alert_query(select(Alert), current_user, school_id)
    if status is not None:
        query = query.where(Alert.status == status)
    if needs_review is not None:
        query = query.where(Alert.needs_review.is_(needs_review))
    if action_needed is not None:
        query = query.where(Alert.action_needed.is_(action_needed))
    if date_from is not None:
        query = query.where(Alert.created_at >= _aware(date_from))
    if date_to is not None:
        query = query.where(Alert.created_at < _aware(date_to))
    query = query.options(*alert_load_options()).order_by(Alert.created_at.desc())
    if event_id is not None:
        query = query.where(Alert.event_id == event_id)
    if classroom_id is not None:
        query = query.where(Alert.classroom_id == classroom_id)
    if device_id is not None:
        query = query.where(Alert.edge_device_id == device_id)
    if severity:
        from app.schemas.alert import SeverityLevel

        try:
            normalized_severity = SeverityLevel.normalize(severity)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        query = query.where(Alert.severity == normalized_severity.value)
    if language:
        query = query.where(Alert.language == language.value)
    if category:
        query = query.where(Alert.categories.like(f'%"{category}"%'))
    if duration_gate:
        query = query.where(Alert.duration_gate == duration_gate)
    query = query.offset(skip)
    if limit is not None:
        query = query.limit(limit)
    result = await db.execute(query)
    return [hydrate_alert(a) for a in result.scalars().all()]


def _aware(value: datetime) -> datetime:
    """Treat a timestamp without a zone as UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


@router.post("/{alert_id}/review", response_model=AlertResponse)
async def review_alert(
    request: Request,
    alert_id: int,
    body: AlertReviewRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(require_alert_reviewer),
):
    """Mark an alert reviewed or resolved. Anyone who can read the alert may review it."""
    result = await db.execute(
        scope_alert_query(select(Alert), current_user)
        .where(Alert.id == alert_id)
        .options(*alert_load_options())
        .with_for_update(of=Alert)
    )
    alert = result.scalar_one_or_none()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    previous = alert.status
    previous_outcome = alert.review_outcome
    previous_note = alert.review_note
    # Back to "needs review" clears the conclusion; otherwise keep it unless a new one is sent.
    if body.status == "active":
        new_outcome, new_note = None, None
    elif body.outcome is not None:
        new_outcome, new_note = body.outcome, body.note
    else:
        new_outcome, new_note = previous_outcome, previous_note
    if (previous, previous_outcome, previous_note) != (body.status, new_outcome, new_note):
        alert.status = body.status
        alert.review_outcome = new_outcome
        alert.review_note = new_note
        # The first person to mark it handled is its acknowledger; back to active clears it.
        newly_acknowledged = body.status != "active" and alert.acknowledged_at is None
        if body.status == "active":
            alert.acknowledged_by_user_id = None
            alert.acknowledged_at = None
        elif newly_acknowledged:
            alert.acknowledged_by_user_id = current_user.id
            alert.acknowledged_at = datetime.now(timezone.utc)
        await record_audit_event(
            db,
            request,
            AuditAction.REVIEW_ALERT,
            AuditResource.ALERT,
            AuditStatus.SUCCESS,
            actor=current_user,
            resource_id=alert.id,
            target=alert.classroom_name_snapshot or alert.location,
            description="User changed an alert's review status.",
            # The note itself stays out of the audit log; only whether one exists.
            metadata={
                "previous_status": previous,
                "new_status": body.status,
                "previous_outcome": previous_outcome,
                "new_outcome": new_outcome,
                "has_note": new_note is not None,
                "acknowledged": newly_acknowledged,
            },
            school_id=alert.school_id,
        )
        await db.commit()
    result = await db.execute(
        select(Alert)
        .where(Alert.id == alert_id)
        .options(*alert_load_options())
        .execution_options(populate_existing=True)
    )
    return hydrate_alert(result.scalar_one())


@router.get("/{alert_id}", response_model=AlertResponse)
async def get_alert(
    alert_id: int,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(require_alert_reviewer),
):
    result = await db.execute(
        scope_alert_query(select(Alert), current_user)
        .where(Alert.id == alert_id)
        .options(*alert_load_options())
    )
    alert = result.scalar_one_or_none()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    return hydrate_alert(alert)
