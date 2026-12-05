"""Counting detected words across alerts (top-words analytics and reports)."""

from __future__ import annotations

import json
import re
from collections import Counter

from app.models.alert import Alert
from app.schemas.alert import WordCount, normalize_term

_REPEATED_LETTERS = re.compile(r"(\w)\1+")
_NOT_WORD = re.compile(r"[^\w\s]")
SEVERITY_COLUMNS = {"LOW": "low", "MEDIUM": "medium", "HIGH": "high"}


def word_group_key(text: str) -> str:
    """Group spelling variants of one word: case, punctuation and stretched letters
    ("yawaa", "YAWA!", "yawwa") all map to "yawa"."""
    return _REPEATED_LETTERS.sub(r"\1", _NOT_WORD.sub("", normalize_term(text))).strip()


def alert_words(alert: Alert) -> list[tuple[str, str | None]]:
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


def count_words(alerts) -> list[WordCount]:
    """Each word counted once per alert, spelling variants grouped, most frequent first."""
    groups: dict[str, dict] = {}
    for alert in alerts:
        level = SEVERITY_COLUMNS.get((alert.severity or "").upper())
        seen: set[str] = set()
        for heard, dictionary_form in alert_words(alert):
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
    return words


# Edge term categories (severity_evidence.term_categories keys) -> plain labels.
CATEGORY_LABELS = {
    "self_harm_directive": "self-harm",
    "self_harm": "self-harm",
    "threat_like_phrase": "threat",
    "threat": "threat",
    "severe_direct_harassment": "harassment",
    "direct_harassment": "harassment",
    "harassment": "harassment",
    "vulgar_insult": "insult",
    "insult": "insult",
    "social_exclusion": "exclusion",
    "slur_or_extortion": "slur",
    "slur": "slur",
    "extortion": "extortion",
    "pressure_request": "pressure",
    "low_risk_monitored_term": "profanity",
    "profanity": "profanity",
    "shaming": "shaming",
}
_CATEGORY_SUFFIXES = ("_phrase", "_term", "_directive")


def category_label(raw: str) -> str:
    """Plain label for a category key ("threat_like_phrase" -> "threat")."""
    key = raw.strip().casefold().replace("-", "_").replace(" ", "_")
    if key in CATEGORY_LABELS:
        return CATEGORY_LABELS[key]
    for suffix in _CATEGORY_SUFFIXES:
        if key.endswith(suffix) and len(key) > len(suffix):
            key = key[: -len(suffix)]
            break
    return key.replace("_", " ").strip()


def alert_categories(alert) -> list[str]:
    """Plain category labels of one alert, deduplicated: the stored categories plus
    the term categories in its severity evidence."""
    raw: list = []
    try:
        stored = json.loads(alert.categories or "[]")
    except (json.JSONDecodeError, TypeError):
        stored = []
    if isinstance(stored, list):
        raw.extend(stored)
    evidence = getattr(alert, "severity_evidence", None)
    if isinstance(evidence, dict):
        term_categories = evidence.get("term_categories")
        if isinstance(term_categories, dict):
            raw.extend(term_categories)
    labels: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        label = category_label(item)
        if label and label not in labels:
            labels.append(label)
    return labels


def count_categories(alerts) -> dict[str, int]:
    """Alerts per plain category label, most frequent first."""
    counter: Counter = Counter()
    for alert in alerts:
        counter.update(alert_categories(alert))
    return dict(sorted(counter.items(), key=lambda item: (-item[1], item[0])))
