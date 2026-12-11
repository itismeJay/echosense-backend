import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timezone, timedelta
from enum import Enum
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from app.database import AsyncSessionLocal, get_db
from app.models.alert import Alert, AlertMatchedTerm, AlertUpdateRecord
from app.models.edge_device import EdgeDevice
from app.models.school_settings import SchoolTerm
from app.models.slur import SlurEntry
from app.schemas.alert import (
    AlertCreate,
    AlertIncidentUpdate,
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
    normalize_term,
)
from app.notifications.push import send_expo_pushes
from app.routers.auth import require_alert_reviewer
from app.services.query_filters import parse_date_bound
from app.services.word_counts import alert_categories, count_words, word_group_key  # noqa: F401
from app.services.room_risk import (
    SEVERITY_WEIGHTS,
    analytics_zone,
    compute_room_risk,
    resolve_period,
    resolve_rooms,
    school_thresholds,
)
from app.services.notification_recipients import resolve_notification_recipients
from app.services.notification_service import (
    NotificationType,
    alert_level,
    alert_place,
    alert_recipient_ids,
    alert_viewer_ids,
    hub,
    notify,
)
from app.services.background import spawn
from app.services.device_auth import authenticate_edge_device
from app.services.audit import (
    AuditAction,
    AuditResource,
    AuditStatus,
    record_audit_event,
)
from app.services.school_access import resolve_school_scope, scope_alert_query
from app.services.school_settings import (
    NEEDS_REVIEW,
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
    push_decision = None
    if not alert.needs_review:
        # School hours/levels decide push at ingest (one settings read), so the response
        # still reports a skipped push. On error, the background delivery decides instead.
        try:
            push_decision = decide_push(
                await get_school_settings(db, classroom.school_id),
                # action_needed is pushed like HIGH whatever its level.
                "HIGH" if alert.action_needed else alert.severity.value,
                alert.event_start_timestamp
                or alert.trigger_timestamp
                or datetime.now(timezone.utc),
            )
        except Exception as exc:
            logger.warning("[ALERT_INGEST] push decision deferred reason=%s", type(exc).__name__)
    if alert.needs_review:
        # Possible but uncertain: saved for review on the dashboard, never pushed.
        push_status, push_last_error, outside_hours = "skipped", NEEDS_REVIEW, None
    elif push_decision is not None and not push_decision.send:
        # Stored and visible on the dashboard, but nobody's phone is woken for it.
        push_status = "skipped"
        push_last_error = push_decision.reason
        outside_hours = push_decision.outside_school_hours
    else:
        push_status, push_last_error, outside_hours = "pending", None, None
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
        push_status=push_status,
        push_last_error=push_last_error,
        outside_school_hours=bool(outside_hours),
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

    if not new_alert.needs_review:
        # In-app fan-out (and its live SSE events), push decision and Expo submission run
        # after the response: the edge must never wait on them. Push status is still
        # recorded on the alert row by the background task.
        spawn(deliver_new_alert(new_alert.id), name=f"alert-delivery-{new_alert.id}")

    return hydrate_alert(new_alert)


async def deliver_new_alert(alert_id: int) -> None:
    """Background delivery for a stored alert, with its own DB session. Never raises."""

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Alert).where(Alert.id == alert_id).options(*alert_load_options())
            )
            new_alert = result.scalar_one_or_none()
            if new_alert is None:
                return
            await _deliver_new_alert(db, new_alert)
    except Exception as exc:
        logger.error(
            "[ALERT_DELIVERY] alert_id=%s failed reason=%s",
            alert_id,
            type(exc).__name__,
            exc_info=exc,
        )
        await _mark_delivery_failed(alert_id)


async def _mark_delivery_failed(alert_id: int) -> None:
    try:
        async with AsyncSessionLocal() as db:
            alert = await db.get(Alert, alert_id)
            if alert is not None and alert.push_status == "pending":
                alert.push_status = "failed"
                alert.push_last_error = "delivery_error"
                await db.commit()
    except Exception as exc:
        logger.error(
            "[ALERT_DELIVERY] alert_id=%s status not recorded reason=%s",
            alert_id,
            type(exc).__name__,
        )


async def _deliver_new_alert(db: AsyncSession, new_alert: Alert) -> None:
    # In-app (always, separate from phone push): HIGH/action_needed → advisers +
    # counselors, MEDIUM → advisers, LOW → nobody.
    await notify_new_alert(db, new_alert)
    if new_alert.push_status != "pending":
        # Push already decided at ingest (outside school hours).
        return
    await _push_alert(db, new_alert)


async def _push_alert(db: AsyncSession, new_alert: Alert) -> None:
    """Decide and submit the phone push for an alert whose push_status is pending."""

    # Who: the room's adviser(s) (B1) plus the school's counselors and admins, at every
    # level; each one's own notify_high (HIGH/action_needed) / medium / low decides.
    escalate = new_alert.action_needed or new_alert.severity.upper() == "HIGH"
    level = "HIGH" if escalate else new_alert.severity.upper()
    if level not in ("HIGH", "MEDIUM", "LOW"):
        level = "HIGH"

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
        return

    recipients = await resolve_notification_recipients(
        db,
        school_id=new_alert.school_id,
        for_alert=True,
        classroom_id=new_alert.classroom_id,
        # School-wide roles only when the alert belongs to a school.
        include_counselors=new_alert.school_id is not None,
        include_admins=new_alert.school_id is not None,
        level=level,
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
        await send_expo_pushes(
            list(recipients.tokens),
            new_alert.id,
            new_alert.severity,
            new_alert.location,
            event_id=new_alert.event_id,
            trigger_type=new_alert.trigger_type,
            is_test=new_alert.test_mode,
            record_status=True,
        )
    else:
        new_alert.push_status = "skipped"
        new_alert.push_last_error = recipients.failure_reason
        await db.commit()


SEVERITY_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
ALERT_UPDATED_EVENT = "alert.updated"
# Activity-log action name (stored as a plain string, like the email-flow actions).
UPDATE_ALERT_ACTION = "UPDATE_ALERT"


def _term_key(source: str, term_id, school_term_id, text: str | None) -> tuple:
    if source == "global":
        return ("global", term_id)
    if source == "school" and school_term_id is not None:
        return ("school", school_term_id)
    return ("unlisted", normalize_term(text or ""))


def _aware_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@router.post("/{event_id}/update", response_model=AlertResponse)
async def update_alert_incident(
    event_id: UUID,
    body: AlertIncidentUpdate,
    db: AsyncSession = Depends(get_db),
    edge_device: EdgeDevice = Depends(authenticate_edge_device),
    update_id_header: str | None = Header(default=None, alias="Update-Id"),
    echosense_update_id: str | None = Header(default=None, alias="X-EchoSense-Update-Id"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """Add to an incident this device already reported. Never lowers severity.

    Answers right after the commit; activity log, the live "alert.updated" event and a
    push (only when severity went up) run in the background.
    """

    # First header present wins: Update-Id, X-EchoSense-Update-Id, Idempotency-Key.
    update_id = next(
        (
            value.strip()
            for value in (update_id_header, echosense_update_id, idempotency_key)
            if value is not None and value.strip()
        ),
        "",
    )
    if not update_id or len(update_id) > 100:
        raise HTTPException(
            status_code=422,
            detail="Update-Id (or X-EchoSense-Update-Id / Idempotency-Key) header is required",
        )

    result = await db.execute(
        select(Alert)
        .where(Alert.event_id == event_id)
        .options(*alert_load_options())
        .with_for_update(of=Alert)
    )
    alert = result.scalar_one_or_none()
    # Another device's alert answers exactly like a missing one.
    if alert is None or alert.edge_device_id != edge_device.id:
        raise HTTPException(status_code=404, detail="Alert not found")

    alert_id = alert.id
    already_applied = await db.scalar(
        select(AlertUpdateRecord.id).where(
            AlertUpdateRecord.alert_id == alert_id, AlertUpdateRecord.update_id == update_id
        )
    )
    if already_applied is not None:
        # A retry of an update already applied: answer the current state, change nothing.
        await db.rollback()
        return hydrate_alert(await _reload_alert(db, alert_id))

    previous_severity = (alert.severity or "LOW").upper()
    new_severity = previous_severity
    if body.severity is not None and SEVERITY_RANK[body.severity.value] > SEVERITY_RANK.get(
        previous_severity, 0
    ):
        new_severity = body.severity.value
    severity_increased = new_severity != previous_severity

    existing_keys = {
        _term_key(term.source, term.term_id, term.school_term_id, term.matched_text)
        for term in alert.matched_terms
    }
    added_terms = 0
    for item in await resolve_matched_terms(body.added_terms, db, alert.school_id):
        key = _term_key(
            item.source,
            item.dictionary_term.term_id if item.dictionary_term is not None else None,
            item.school_term.id if item.school_term is not None else None,
            item.matched_text,
        )
        if key in existing_keys:
            continue
        existing_keys.add(key)
        added_terms += 1
        alert.matched_terms.append(
            AlertMatchedTerm(
                source=item.source,
                dictionary_term=item.dictionary_term,
                school_term=item.school_term,
                reported_language=item.reported_language,
                matched_text=item.matched_text,
                match_type=item.match_type,
            )
        )
    if body.added_evidence:
        alert.monitored_word_occurrences = list(alert.monitored_word_occurrences or []) + list(
            body.added_evidence
        )

    if added_terms:
        alert.monitored_word_detected = True

    observed_at = _aware_utc(body.observed_at)
    if alert.event_end_timestamp is None or observed_at > _aware_utc(alert.event_end_timestamp):
        if alert.event_start_timestamp is None or observed_at >= _aware_utc(
            alert.event_start_timestamp
        ):
            alert.event_end_timestamp = observed_at

    alert.occurrence_count = body.occurrence_count
    alert.severity = new_severity
    if body.reason is not None:
        alert.update_reason = body.reason
    alert.updated_at = datetime.now(timezone.utc)
    push_after = severity_increased and not alert.needs_review
    if push_after:
        alert.push_status = "pending"
        alert.push_last_error = None
    db.add(AlertUpdateRecord(alert_id=alert_id, update_id=update_id))
    try:
        await db.commit()
    except IntegrityError:
        # The same Update-Id raced in from a retry: the first one won.
        await db.rollback()
        return hydrate_alert(await _reload_alert(db, alert_id))

    spawn(
        deliver_alert_update(
            alert_id,
            update_id=update_id,
            device_code=edge_device.device_code,
            previous_severity=previous_severity,
            added_terms=added_terms,
            push=push_after,
        ),
        name=f"alert-update-{alert_id}",
    )
    return hydrate_alert(await _reload_alert(db, alert_id))


async def _reload_alert(db: AsyncSession, alert_id: int) -> Alert:
    result = await db.execute(
        select(Alert)
        .where(Alert.id == alert_id)
        .options(*alert_load_options())
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def deliver_alert_update(
    alert_id: int,
    *,
    update_id: str,
    device_code: str,
    previous_severity: str,
    added_terms: int,
    push: bool,
) -> None:
    """Background work for an applied update, with its own sessions. Never raises."""

    try:
        async with AsyncSessionLocal() as db:
            alert = await _reload_alert(db, alert_id)
            await record_audit_event(
                db,
                None,
                UPDATE_ALERT_ACTION,
                AuditResource.ALERT,
                AuditStatus.SUCCESS,
                actor_role="device",
                resource_id=alert.id,
                target=alert.classroom_name_snapshot or alert.location,
                description="Device updated an ongoing incident.",
                # Counts and levels only: never the words or the transcript.
                metadata={
                    "update_id": update_id,
                    "device_code": device_code,
                    "previous_severity": previous_severity,
                    "new_severity": alert.severity,
                    "occurrence_count": alert.occurrence_count,
                    "added_terms": added_terms,
                },
                school_id=alert.school_id,
            )
            await db.commit()
    except Exception as exc:
        logger.error(
            "[ALERT_UPDATE] alert_id=%s activity log failed reason=%s",
            alert_id,
            type(exc).__name__,
        )

    try:
        async with AsyncSessionLocal() as db:
            alert = await _reload_alert(db, alert_id)
            viewers = await alert_viewer_ids(
                db, school_id=alert.school_id, classroom_id=alert.classroom_id
            )
            # Hydrate last: it rewrites JSON columns in place, so no query may follow.
            state = AlertResponse.model_validate(hydrate_alert(alert)).model_dump(mode="json")
            for user_id in viewers:
                hub.publish(user_id, ALERT_UPDATED_EVENT, state)
    except Exception as exc:
        logger.error(
            "[ALERT_UPDATE] alert_id=%s live event failed reason=%s",
            alert_id,
            type(exc).__name__,
            exc_info=exc,
        )

    if not push:
        return
    try:
        async with AsyncSessionLocal() as db:
            alert = await _reload_alert(db, alert_id)
            if alert.push_status == "pending":
                await _push_alert(db, alert)
    except Exception as exc:
        logger.error(
            "[ALERT_UPDATE] alert_id=%s push failed reason=%s",
            alert_id,
            type(exc).__name__,
        )
        await _mark_delivery_failed(alert_id)


async def notify_new_alert(db: AsyncSession, alert: Alert) -> None:
    try:
        recipients = await alert_recipient_ids(
            db,
            school_id=alert.school_id,
            classroom_id=alert.classroom_id,
            severity=alert.severity,
            action_needed=bool(alert.action_needed),
            needs_review=bool(alert.needs_review),
        )
    except Exception as exc:  # never break alert ingest
        logger.warning("[NOTIFY] recipients failed reason=%s", type(exc).__name__)
        return
    level = alert_level(alert)
    await notify(
        recipients,
        NotificationType.ALERT_NEW,
        f"{'Action needed' if alert.action_needed else level.title()} alert in {alert_place(alert)}",
        "A possible bullying incident was detected. Review it on the dashboard.",
        link=f"/alerts/{alert.id}",
        alert_id=alert.id,
    )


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

        for cat in alert_categories(alert):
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

        cat_counter.update(alert_categories(a))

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


class SeverityFilter(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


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
    zone = await analytics_zone(db, resolve_school_scope(current_user, school_id))
    date_from = parse_date_bound(from_, "from", end_of_day=False, tz=zone)
    date_to = parse_date_bound(to, "to", end_of_day=True, tz=zone)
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
    words = count_words(alerts)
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
    scoped_school, rooms = await resolve_rooms(db, current_user, school_id, classroom_id)
    zone = await analytics_zone(
        db, scoped_school or (rooms[0].school_id if classroom_id and rooms else None)
    )
    period = resolve_period(from_, to, zone)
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
        timezone=zone.key,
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
    zone = await analytics_zone(db, resolve_school_scope(current_user, school_id))
    today = datetime.now(zone).date()
    today_start = datetime.combine(today, time.min, tzinfo=zone)
    week_start = datetime.combine(today - timedelta(days=today.weekday()), time.min, tzinfo=zone)

    all_result = await db.execute(_analytics_query(current_user, school_id, classroom_id))
    all_alerts = all_result.scalars().all()

    today_alerts = [a for a in all_alerts if a.created_at and _aware(a.created_at) >= today_start]
    week_alerts = [a for a in all_alerts if a.created_at and _aware(a.created_at) >= week_start]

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
        if body.status != "active" and (previous != body.status or newly_acknowledged):
            recipients = await alert_recipient_ids(
                db,
                school_id=alert.school_id,
                classroom_id=alert.classroom_id,
                severity=alert.severity,
                action_needed=bool(alert.action_needed),
                needs_review=bool(alert.needs_review),
            )
            verb = "acknowledged" if newly_acknowledged else body.status
            await notify(
                [uid for uid in recipients if uid != current_user.id],
                NotificationType.ALERT_REVIEWED,
                f"Alert in {alert_place(alert)} {verb}",
                f"{current_user.email} marked it {body.status}.",
                link=f"/alerts/{alert.id}",
                alert_id=alert.id,
            )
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
