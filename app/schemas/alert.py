from datetime import datetime
from enum import StrEnum
import math
import re
from typing import Annotated, Any, Dict, List, Literal, Optional
import unicodedata
from uuid import UUID

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    PrivateAttr,
    Field,
    field_validator,
    model_validator,
)

from app.languages import DictionaryLanguageCode, LanguageCode

MAX_ALERT_TRANSCRIPT_LENGTH = 10_000
MAX_EVIDENCE_ITEMS = 50
MAX_EVIDENCE_STRING_LENGTH = 200
MAX_EVIDENCE_TOTAL_CHARACTERS = 16_000
MAX_WAVEFORM_POINTS = 256
REVIEW_NOTICE = "Unverified possible-aggression alert. Human review required."
SUPPORTED_SCHEMA_VERSIONS = frozenset({2})
MAX_STRUCTURED_EVIDENCE_ITEMS = 256
MAX_STRUCTURED_EVIDENCE_DEPTH = 8
MAX_STRUCTURED_EVIDENCE_STRING_LENGTH = 10_000
MAX_STRUCTURED_EVIDENCE_CHARACTERS = 64_000

PROHIBITED_AUDIO_KEYS = frozenset(
    {
        "raw_audio",
        "raw_pcm",
        "pcm",
        "pcm_samples",
        "audio_bytes",
        "audio_blob",
        "audio_base64",
        "wav",
        "waveform_bytes",
        "recorded_audio",
    }
)
PROHIBITED_DEBUG_KEYS = frozenset(
    {
        "raw_vosk_text",
        "vosk_partial",
        "debug_transcript",
        "partial_transcript",
        "audio_debug",
    }
)


class SeverityLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"

    @classmethod
    def normalize(cls, value):
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise ValueError("severity must be LOW, MEDIUM, or HIGH")
        try:
            return cls(value.strip().upper())
        except ValueError as exc:
            raise ValueError("severity must be LOW, MEDIUM, or HIGH") from exc


class TriggerType(StrEnum):
    KEYWORD = "KEYWORD"
    ACOUSTIC = "ACOUSTIC"
    TEST = "TEST"

    @classmethod
    def normalize(cls, value):
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise ValueError("trigger_type must be KEYWORD, ACOUSTIC, or TEST")
        try:
            return cls(value.strip().upper())
        except ValueError as exc:
            raise ValueError("trigger_type must be KEYWORD, ACOUSTIC, or TEST") from exc


def _normalized_privacy_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).strip().casefold()).strip("_")


def validate_structured_evidence(value: Any, *, field_name: str) -> Any:
    """Validate bounded JSON evidence without assigning detector-specific semantics."""

    character_count = 0

    def visit(item: Any, depth: int) -> None:
        nonlocal character_count
        if depth > MAX_STRUCTURED_EVIDENCE_DEPTH:
            raise ValueError(
                f"{field_name} exceeds the maximum nesting depth of {MAX_STRUCTURED_EVIDENCE_DEPTH}"
            )
        if isinstance(item, dict):
            if len(item) > MAX_STRUCTURED_EVIDENCE_ITEMS:
                raise ValueError(
                    f"{field_name} objects may contain at most {MAX_STRUCTURED_EVIDENCE_ITEMS} keys"
                )
            for key, nested in item.items():
                normalized_key = _normalized_privacy_key(key)
                if normalized_key in PROHIBITED_AUDIO_KEYS:
                    raise ValueError(f"prohibited raw-audio field: {key}")
                if normalized_key in PROHIBITED_DEBUG_KEYS:
                    raise ValueError(f"prohibited debug speech field: {key}")
                character_count += len(str(key))
                visit(nested, depth + 1)
            return
        if isinstance(item, (list, tuple)):
            if len(item) > MAX_STRUCTURED_EVIDENCE_ITEMS:
                raise ValueError(
                    f"{field_name} arrays may contain at most {MAX_STRUCTURED_EVIDENCE_ITEMS} items"
                )
            for nested in item:
                visit(nested, depth + 1)
            return
        if isinstance(item, str):
            if len(item) > MAX_STRUCTURED_EVIDENCE_STRING_LENGTH:
                raise ValueError(f"{field_name} contains an oversized string")
            character_count += len(item)
            return
        if (
            isinstance(item, bool)
            or item is None
            or isinstance(item, int)
            or isinstance(item, (datetime, UUID, StrEnum))
        ):
            return
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError(f"{field_name} numeric evidence must be finite")
            return
        raise ValueError(f"{field_name} must contain JSON-compatible evidence")

    visit(value, 0)
    if character_count > MAX_STRUCTURED_EVIDENCE_CHARACTERS:
        raise ValueError(
            f"{field_name} exceeds the maximum total character count of "
            f"{MAX_STRUCTURED_EVIDENCE_CHARACTERS}"
        )
    return value


BoundedEvidenceString = Annotated[
    str,
    Field(min_length=1, max_length=MAX_EVIDENCE_STRING_LENGTH),
]


NEEDS_REVIEW_MARKER = "needs_review:true"
ACTION_NEEDED_MARKER = "action_needed:true"
ACTION_NEEDED_REASON_PREFIX = "action_needed_reason:"
MAX_ACTION_NEEDED_REASON_LENGTH = 200


class SeverityEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: SeverityLevel
    reasons: List[BoundedEvidenceString] = Field(
        min_length=1,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    term_categories: Dict[BoundedEvidenceString, List[BoundedEvidenceString]] = Field(
        default_factory=dict,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    supporting_evidence: List[BoundedEvidenceString] = Field(
        default_factory=list,
        max_length=MAX_EVIDENCE_ITEMS,
    )

    @field_validator("level", mode="before")
    @classmethod
    def normalize_level(cls, value):
        return SeverityLevel.normalize(value)

    @field_validator("term_categories")
    @classmethod
    def bound_term_category_values(cls, value):
        for phrases in value.values():
            if len(phrases) > MAX_EVIDENCE_ITEMS:
                raise ValueError(
                    f"term category phrase lists may contain at most {MAX_EVIDENCE_ITEMS} items"
                )
        return value

    @model_validator(mode="after")
    def bound_total_characters(self):
        total = sum(len(reason) for reason in self.reasons)
        total += sum(len(item) for item in self.supporting_evidence)
        total += sum(
            len(category) + sum(len(phrase) for phrase in phrases)
            for category, phrases in self.term_categories.items()
        )
        if total > MAX_EVIDENCE_TOTAL_CHARACTERS:
            raise ValueError("severity evidence exceeds the maximum total character count")
        return self


def normalize_term(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).strip().casefold().split())


DICTIONARY_LANGUAGE_VALUES = frozenset(code.value for code in DictionaryLanguageCode)


class MatchedTermCreate(BaseModel):
    """One term the device matched.

    Deliberately lenient: a real alert must never be rejected because the device's
    evidence disagrees with the backend dictionary. Unknown languages are dropped, and
    the router stores terms the dictionary does not hold as "unlisted".
    """

    model_config = ConfigDict(extra="ignore")

    term_id: Optional[int] = None
    term: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("term", "matched_text"),
    )
    language: Optional[DictionaryLanguageCode] = None
    match_type: str = "exact"
    # "school" means term_id is a school_terms id (from /devices/me/config).
    source: Optional[str] = None

    @field_validator("term_id", mode="before")
    @classmethod
    def ignore_invalid_term_id(cls, value):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return None
        return value

    @field_validator("term", mode="before")
    @classmethod
    def clean_term(cls, value):
        if value is None:
            return None
        text = " ".join(str(value).split())
        # Stored in a 100-character column; a longer phrase is kept, truncated.
        return text[:100] or None

    @field_validator("language", mode="before")
    @classmethod
    def ignore_unknown_language(cls, value):
        normalized = str(value or "").strip().lower()
        return normalized if normalized in DICTIONARY_LANGUAGE_VALUES else None

    @field_validator("match_type", mode="before")
    @classmethod
    def clean_match_type(cls, value):
        text = str(value or "").strip()[:30]
        return text or "exact"

    @field_validator("source", mode="before")
    @classmethod
    def clean_source(cls, value):
        text = str(value or "").strip().lower()[:30]
        return text or None

    @model_validator(mode="after")
    def require_term_identifier(self):
        if self.term_id is None and self.term is None:
            raise ValueError("matched term must include term_id or term")
        return self


class MatchedTermResponse(BaseModel):
    """A matched term linked to the global dictionary (unchanged contract)."""

    model_config = ConfigDict(from_attributes=True)

    term_id: int
    term: str
    language: DictionaryLanguageCode
    match_type: str


class UnlistedTermResponse(BaseModel):
    """A matched term the global dictionary does not hold.

    source is "school" (one school's own word) or "unlisted" (stored as the device sent it).
    Kept out of matched_terms so older clients, which require term_id there, keep working.
    """

    model_config = ConfigDict(from_attributes=True)

    term: str
    language: Optional[DictionaryLanguageCode] = None
    match_type: str
    source: str


class AlertCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _action_needed_from_marker: bool = PrivateAttr(default=False)

    event_id: UUID
    schema_version: int = Field(ge=1, strict=True)
    trigger_type: TriggerType
    severity: SeverityLevel
    severity_reasons: List[BoundedEvidenceString] = Field(
        min_length=1,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    review_message: str = Field(max_length=500)
    device_identifier: Optional[str] = Field(default=None, min_length=1, max_length=100)
    device_source: Optional[Dict[str, Any]] = Field(
        default=None,
        min_length=1,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    event_start_timestamp: datetime
    event_end_timestamp: datetime
    severity_evidence: Optional[SeverityEvidence] = None
    monitored_terms: List[Any] = Field(default_factory=list, max_length=MAX_EVIDENCE_ITEMS)
    monitored_word_detected: bool = False
    monitored_word_occurrences: List[Dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    acoustic_trigger_evidence: Optional[Dict[str, Any]] = None
    detailed_acoustic_evidence: Optional[Dict[str, Any]] = None
    tone_evidence: Optional[Dict[str, Any]] = None
    repetition_evidence: Optional[Dict[str, Any]] = None
    direct_address_evidence: Optional[Dict[str, Any]] = None
    laughter_context: Optional[Dict[str, Any]] = None
    transcription_status: Optional[str] = Field(default=None, max_length=100)
    processing_latency: Optional[Dict[str, Any]] = None
    dropped_data_metrics: Optional[Dict[str, Any]] = None
    collector_statuses: Optional[Dict[str, Any] | List[Any]] = None
    event_delivery_summary: Optional[Dict[str, Any]] = None
    extension_count: int = Field(default=0, ge=0)
    extension_reasons: List[BoundedEvidenceString] = Field(
        default_factory=list,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    maximum_duration_reached: bool = False
    pre_trigger_seconds: Optional[float] = Field(default=None, ge=0.0, le=3600.0)
    post_trigger_seconds: Optional[float] = Field(default=None, ge=0.0, le=3600.0)
    trigger_timestamp: Optional[datetime] = None
    test_mode: bool = False
    # Possible but uncertain detection: stored for review on the dashboard, never pushed.
    needs_review: bool = False
    # Edge A8: needs prompt action (threat, self-harm, repeated HIGH). Pushed to the
    # classroom's adviser and the school's counselors.
    action_needed: bool = False
    action_needed_reason: Optional[str] = Field(
        default=None, max_length=MAX_ACTION_NEEDED_REASON_LENGTH
    )
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    duration: Optional[float] = Field(default=None, ge=0.0, le=3600.0)
    location: Optional[str] = Field(default="Classroom", max_length=200)
    transcribed_text: Optional[str] = Field(
        default=None,
        max_length=MAX_ALERT_TRANSCRIPT_LENGTH,
        validation_alias=AliasChoices("transcribed_text", "transcript"),
    )
    detected_words: Optional[List[Annotated[str, Field(max_length=100)]]] = Field(
        default=None,
        max_length=100,
    )
    yamnet_class: Optional[str] = Field(default=None, max_length=200)
    yamnet_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    yamnet_ran: Optional[bool] = None
    emotion: Optional[str] = Field(default=None, max_length=100)
    rms: Optional[float] = None
    energy_variance: Optional[float] = None
    zero_crossing_rate: Optional[float] = None
    peak_to_average: Optional[float] = None
    waveform_snapshot: Optional[List[Annotated[int, Field(ge=0, le=32768)]]] = Field(
        default=None, max_length=MAX_WAVEFORM_POINTS
    )
    # v2 fields
    categories: Optional[List[Annotated[str, Field(max_length=100)]]] = Field(
        default=None,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    language: LanguageCode = LanguageCode.UNKNOWN
    language_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    matched_terms: List[MatchedTermCreate] = Field(
        default_factory=list,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    hard_hits: Optional[List[Annotated[str, Field(max_length=100)]]] = Field(
        default=None,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    soft_hits: Optional[List[Annotated[str, Field(max_length=100)]]] = Field(
        default=None,
        max_length=MAX_EVIDENCE_ITEMS,
    )
    duration_gate: Optional[str] = Field(default=None, max_length=20)
    required_duration: Optional[float] = Field(default=None, ge=0.0, le=3600.0)

    @model_validator(mode="before")
    @classmethod
    def reject_recursive_private_content(cls, value):
        if isinstance(value, dict):
            validate_structured_evidence(value, field_name="alert payload")
        return value

    @field_validator("schema_version")
    @classmethod
    def require_supported_schema_version(cls, value: int) -> int:
        if value not in SUPPORTED_SCHEMA_VERSIONS:
            supported = ", ".join(str(item) for item in sorted(SUPPORTED_SCHEMA_VERSIONS))
            raise ValueError(f"schema_version must be one of: {supported}")
        return value

    @field_validator("trigger_type", mode="before")
    @classmethod
    def normalize_trigger_type(cls, value):
        return TriggerType.normalize(value)

    @field_validator("device_identifier")
    @classmethod
    def normalize_device_identifier(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("device_identifier must not be blank")
        return normalized

    @field_validator("severity", mode="before")
    @classmethod
    def normalize_severity(cls, value):
        return SeverityLevel.normalize(value)

    @model_validator(mode="after")
    def require_new_event_transcript(self):
        if self.transcription_status == "complete" and (
            self.transcribed_text is None or not self.transcribed_text.strip()
        ):
            raise ValueError("transcript must be nonblank when transcription_status is complete")
        return self

    @model_validator(mode="after")
    def validate_finalized_contract(self):
        if self.device_identifier is None and self.device_source is None:
            raise ValueError("device_identifier or device_source is required")
        if self.event_start_timestamp.tzinfo is None or self.event_end_timestamp.tzinfo is None:
            raise ValueError("event timestamps must include a timezone")
        if self.event_end_timestamp < self.event_start_timestamp:
            raise ValueError("event_end_timestamp must not be earlier than event_start_timestamp")
        if self.review_message != REVIEW_NOTICE:
            raise ValueError(f"review_message must equal: {REVIEW_NOTICE}")
        if self.trigger_type == TriggerType.TEST and not self.test_mode:
            raise ValueError("TEST trigger_type requires test_mode=true")
        if self.trigger_type != TriggerType.TEST and self.test_mode:
            raise ValueError("test_mode=true requires trigger_type=TEST")
        return self

    @model_validator(mode="after")
    def accept_legacy_needs_review_marker(self):
        # Older edges flag it only as "needs_review:true" in supporting_evidence.
        if (
            self.severity_evidence is not None
            and NEEDS_REVIEW_MARKER in self.severity_evidence.supporting_evidence
        ):
            self.needs_review = True
        return self

    @model_validator(mode="after")
    def accept_action_needed_marker(self):
        # Edges without the top-level field flag it only in supporting_evidence.
        if self.action_needed or self.severity_evidence is None:
            return self
        supporting = self.severity_evidence.supporting_evidence
        if ACTION_NEEDED_MARKER not in supporting:
            return self
        self.action_needed = True
        if self.action_needed_reason is None:
            reason = next(
                (
                    item[len(ACTION_NEEDED_REASON_PREFIX) :].strip()
                    for item in supporting
                    if item.startswith(ACTION_NEEDED_REASON_PREFIX)
                ),
                "",
            )
            self.action_needed_reason = reason[:MAX_ACTION_NEEDED_REASON_LENGTH] or None
        # Not part of the request as sent: kept out of the duplicate fingerprint.
        self._action_needed_from_marker = True
        return self

    @model_validator(mode="after")
    def require_matching_severity_evidence_level(self):
        if self.severity_evidence is not None and self.severity_evidence.level != self.severity:
            raise ValueError("severity_evidence.level must match severity")
        return self

    @model_validator(mode="after")
    def require_finite_numeric_evidence(self):
        values = (
            self.confidence,
            self.duration,
            self.yamnet_score,
            self.rms,
            self.energy_variance,
            self.zero_crossing_rate,
            self.peak_to_average,
            self.required_duration,
            self.pre_trigger_seconds,
            self.post_trigger_seconds,
        )
        if any(value is not None and not math.isfinite(value) for value in values):
            raise ValueError("numeric alert evidence must be finite")
        return self

    @field_validator("monitored_word_occurrences")
    @classmethod
    def validate_monitored_word_confidence(cls, value):
        def visit(item):
            if isinstance(item, dict):
                for key, nested in item.items():
                    if _normalized_privacy_key(key) == "confidence":
                        if (
                            isinstance(nested, bool)
                            or not isinstance(nested, (int, float))
                            or not math.isfinite(float(nested))
                            or not 0.0 <= float(nested) <= 1.0
                        ):
                            raise ValueError("monitored-word confidence must be between 0 and 1")
                    visit(nested)
            elif isinstance(item, list):
                for nested in item:
                    visit(nested)

        visit(value)
        return value

    @model_validator(mode="after")
    def validate_yamnet_evidence(self):
        if self.yamnet_ran is None:
            return self

        if not self.yamnet_ran:
            self.yamnet_class = "NotRun"
            self.yamnet_score = 0.0
            return self

        label = (self.yamnet_class or "").strip()
        if not label or label.casefold() == "notrun":
            raise ValueError(
                "yamnet_class must be an actual non-empty label when yamnet_ran is true"
            )
        if (
            self.yamnet_score is None
            or not math.isfinite(self.yamnet_score)
            or not 0.0 <= self.yamnet_score <= 1.0
        ):
            raise ValueError("yamnet_score must be between 0 and 1 when yamnet_ran is true")

        self.yamnet_class = label
        return self


class AcknowledgedBy(BaseModel):
    """Who marked the alert reviewed/resolved. Users have no display name; name is the email."""

    id: int
    name: str
    role: str


class AlertResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_id: Optional[UUID] = None
    schema_version: Optional[int] = None
    trigger_type: Optional[TriggerType] = None
    device_id: Optional[UUID] = None
    device_code: Optional[str] = None
    device_display_name: Optional[str] = None
    classroom_id: Optional[UUID] = None
    school_id: Optional[UUID] = None
    classroom_name: Optional[str] = None
    school_name: Optional[str] = None
    severity: str
    severity_level: SeverityLevel
    severity_reasons: Optional[List[str]] = None
    review_message: Optional[str] = None
    device_identifier: Optional[str] = None
    device_source: Optional[Dict[str, Any]] = None
    event_start_timestamp: Optional[datetime] = None
    event_end_timestamp: Optional[datetime] = None
    severity_evidence: Optional[SeverityEvidence] = None
    monitored_terms: Optional[List[Any]] = None
    monitored_word_detected: Optional[bool] = None
    monitored_word_occurrences: Optional[List[Dict[str, Any]]] = None
    acoustic_trigger_evidence: Optional[Dict[str, Any]] = None
    detailed_acoustic_evidence: Optional[Dict[str, Any]] = None
    tone_evidence: Optional[Dict[str, Any]] = None
    repetition_evidence: Optional[Dict[str, Any]] = None
    direct_address_evidence: Optional[Dict[str, Any]] = None
    laughter_context: Optional[Dict[str, Any]] = None
    transcript: Optional[str] = None
    transcription_status: Optional[str] = None
    processing_latency: Optional[Dict[str, Any]] = None
    dropped_data_metrics: Optional[Dict[str, Any]] = None
    collector_statuses: Optional[Dict[str, Any] | List[Any]] = None
    event_delivery_summary: Optional[Dict[str, Any]] = None
    extension_count: Optional[int] = None
    extension_reasons: Optional[List[str]] = None
    maximum_duration_reached: Optional[bool] = None
    pre_trigger_seconds: Optional[float] = None
    post_trigger_seconds: Optional[float] = None
    trigger_timestamp: Optional[datetime] = None
    test_mode: bool = False
    needs_review: bool = False
    action_needed: bool = False
    action_needed_reason: Optional[str] = None
    delivery_status: str = "stored"
    push_status: Optional[
        Literal["pending", "accepted", "partial", "rejected", "failed", "skipped"]
    ] = None
    # Stored but not pushed because it happened outside the school's hours.
    outside_school_hours: bool = False
    confidence: Optional[float] = None
    duration: Optional[float] = None
    location: Optional[str] = None
    status: str
    review_outcome: Optional[str] = None
    review_note: Optional[str] = None
    acknowledged_by: Optional[AcknowledgedBy] = None
    acknowledged_at: Optional[datetime] = None
    created_at: datetime
    transcribed_text: Optional[str] = None
    detected_words: Optional[List[str]] = None
    yamnet_class: Optional[str] = None
    yamnet_score: Optional[float] = None
    yamnet_ran: Optional[bool] = None
    emotion: Optional[str] = None
    rms: Optional[float] = None
    energy_variance: Optional[float] = None
    zero_crossing_rate: Optional[float] = None
    peak_to_average: Optional[float] = None
    waveform_snapshot: Optional[List[int]] = None
    # v2 fields
    categories: Optional[List[str]] = None
    language: LanguageCode
    language_confidence: Optional[float] = None
    matched_terms: List[MatchedTermResponse] = Field(default_factory=list)
    unlisted_terms: List[UnlistedTermResponse] = Field(default_factory=list)
    hard_hits: Optional[List[str]] = None
    soft_hits: Optional[List[str]] = None
    duration_gate: Optional[str] = None
    required_duration: Optional[float] = None
    occurrence_count: Optional[int] = None
    update_reason: Optional[str] = None
    updated_at: Optional[datetime] = None
    review_notice: str = REVIEW_NOTICE

    @model_validator(mode="before")
    @classmethod
    def expose_compatible_and_canonical_severity(cls, value):
        if isinstance(value, dict):
            data = dict(value)
        else:
            data = {
                field: getattr(value, field, None)
                for field in cls.model_fields
                if field
                not in {
                    "severity_level",
                    "review_notice",
                    "unlisted_terms",
                    "acknowledged_by",
                }
            }
            acknowledger = getattr(value, "acknowledged_by_user", None)
            data["acknowledged_by"] = (
                {
                    "id": acknowledger.id,
                    "name": acknowledger.email,
                    "role": "super_admin" if acknowledger.is_super_admin else acknowledger.role,
                }
                if acknowledger is not None
                else None
            )
            all_terms = list(data.get("matched_terms") or [])
            data["matched_terms"] = [
                term for term in all_terms if getattr(term, "term_id", None) is not None
            ]
            data["unlisted_terms"] = [
                term for term in all_terms if getattr(term, "term_id", None) is None
            ]
        level = SeverityLevel.normalize(data.get("severity"))
        data["severity"] = level.value.lower()
        data["severity_level"] = level
        if data.get("transcript") is None:
            data["transcript"] = data.get("transcribed_text")
        # alerts.status is nullable and has no server default; a row written outside the
        # ORM must not take down the whole alert list.
        if data.get("status") is None:
            data["status"] = "active"
        return data


class AlertUpdate(BaseModel):
    status: Optional[str] = None


class AlertIncidentUpdate(BaseModel):
    """POST /alerts/{event_id}/update: the same device reporting more of one incident."""

    model_config = ConfigDict(extra="forbid")

    added_terms: List[MatchedTermCreate] = Field(
        default_factory=list, max_length=MAX_EVIDENCE_ITEMS
    )
    added_evidence: List[Dict[str, Any]] = Field(
        default_factory=list, max_length=MAX_EVIDENCE_ITEMS
    )
    occurrence_count: int = Field(ge=1, le=100_000)
    severity: Optional[SeverityLevel] = None
    reason: Optional[str] = Field(default=None, max_length=200)
    observed_at: datetime

    @model_validator(mode="before")
    @classmethod
    def reject_recursive_private_content(cls, value):
        if isinstance(value, dict):
            validate_structured_evidence(value, field_name="alert update")
        return value

    @field_validator("severity", mode="before")
    @classmethod
    def normalize_severity(cls, value):
        return None if value is None else SeverityLevel.normalize(value)

    @field_validator("reason", mode="before")
    @classmethod
    def clean_reason(cls, value):
        if value is None:
            return None
        text = " ".join(str(value).split())
        return text or None


class TopWord(BaseModel):
    word: str
    count: int


class WordCount(BaseModel):
    """How often one monitored word (spelling variants grouped) was detected."""

    word: str
    count: int
    low: int
    medium: int
    high: int
    variants: List[str]


class TopWordsResponse(BaseModel):
    total_alerts: int
    total_detections: int
    words: List[WordCount]


class AlertAnalyticsResponse(BaseModel):
    total_alerts: int
    by_category: Dict[str, int]
    by_language: Dict[str, int]
    by_severity: Dict[str, int]
    by_duration_gate: Dict[str, int]
    top_detected_words: List[TopWord]


class PeriodStats(BaseModel):
    total: int
    high: int
    medium: int
    low: int
    most_common_category: Optional[str] = None
    most_common_language: Optional[str] = None


class AlertSummaryResponse(BaseModel):
    today: PeriodStats
    this_week: PeriodStats
    all_time: PeriodStats


AlertReviewStatus = Literal["active", "reviewed", "resolved"]
AlertReviewOutcome = Literal["confirmed_bullying", "false_alert", "joking_banter", "misheard"]
ALERT_REVIEW_OUTCOMES: tuple[str, ...] = (
    "confirmed_bullying",
    "false_alert",
    "joking_banter",
    "misheard",
)


class AlertReviewRequest(BaseModel):
    """Staff mark an alert reviewed or resolved, or set it back to needing review.

    An outcome and note may only accompany reviewed/resolved; going back to active clears both.
    """

    model_config = ConfigDict(extra="forbid")

    status: AlertReviewStatus
    outcome: Optional[AlertReviewOutcome] = None
    note: Optional[str] = Field(default=None, max_length=500)

    @field_validator("note")
    @classmethod
    def _blank_note_is_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @model_validator(mode="after")
    def _outcome_needs_review(self):
        if self.status == "active" and (self.outcome is not None or self.note is not None):
            raise ValueError(
                "outcome and note are only allowed when status is reviewed or resolved"
            )
        if self.note is not None and self.outcome is None:
            raise ValueError("a note needs an outcome")
        return self


class RiskTrend(BaseModel):
    previous_score: int
    change: int
    change_percent: Optional[float] = None
    direction: Literal["up", "down", "same"]


class RoomRiskItem(BaseModel):
    classroom_id: UUID
    classroom_name: str
    school_id: UUID
    low: int
    medium: int
    high: int
    total: int
    action_needed: int
    acknowledged: int
    open: int
    score: int
    level: Literal["normal", "watch", "action_needed"]
    level_label: str
    watch_threshold: float
    action_threshold: float
    trend: RiskTrend


class RiskThresholdsOut(BaseModel):
    watch: int
    action_needed: int
    per_days: int = 7


class RoomRiskResponse(BaseModel):
    from_: datetime = Field(serialization_alias="from")
    to: datetime
    previous_from: datetime
    previous_to: datetime
    period_days: float
    timezone: str
    weights: Dict[str, int]
    thresholds: Optional[RiskThresholdsOut] = None
    rooms: List[RoomRiskItem]
