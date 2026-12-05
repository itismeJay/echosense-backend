"""GET /alerts/analytics/top-words: per-word counts, variants grouped, scoped per role."""

import json
from datetime import datetime, timezone

import pytest

from app.database import AsyncSessionLocal
from app.models.alert import Alert, AlertMatchedTerm
from app.models.slur import SlurEntry
from app.routers.alerts import word_group_key
from tests.conftest import auth_headers
from tests.test_multi_room_management import rooms  # noqa: F401

URL = "/alerts/analytics/top-words"


def _alert(school, room, severity, words, *, needs_review=False, created_at=None, terms=()):
    alert = Alert(
        school_id=school,
        classroom_id=room,
        severity=severity,
        confidence=0.9,
        duration=1.0,
        language="ceb",
        detected_words=json.dumps(words),
        needs_review=needs_review,
        matched_terms=list(terms),
    )
    if created_at is not None:
        alert.created_at = created_at
    return alert


@pytest.fixture
async def seeded(rooms):  # noqa: F811
    async with AsyncSessionLocal() as session:
        yawa = SlurEntry(slur_text="yawa", language="ceb", severity_weight=0.5)
        session.add(yawa)
        await session.flush()
        session.add_all(
            [
                # A101 (alpha_staff's room)
                _alert(rooms["alpha"], rooms["a101"], "HIGH", ["yawa", "buang"]),
                _alert(rooms["alpha"], rooms["a101"], "MEDIUM", ["Yawaa!"]),
                _alert(
                    rooms["alpha"],
                    rooms["a101"],
                    "LOW",
                    [],
                    terms=[
                        AlertMatchedTerm(
                            source="global", dictionary_term=yawa, matched_text="yawwa"
                        )
                    ],
                ),
                _alert(
                    rooms["alpha"],
                    rooms["a101"],
                    "LOW",
                    ["buang"],
                    created_at=datetime(2026, 1, 15, tzinfo=timezone.utc),
                ),
                _alert(rooms["alpha"], rooms["a101"], "HIGH", ["yawa"], needs_review=True),
                # A102 (another room, same school)
                _alert(rooms["alpha"], rooms["a102"], "HIGH", ["gago"]),
                # B201 (another school)
                _alert(rooms["beta"], rooms["b201"], "HIGH", ["bogo", "yawa"]),
            ]
        )
        await session.commit()
    return rooms


def _by_word(body):
    return {item["word"]: item for item in body["words"]}


def test_word_group_key_merges_spelling_variants():
    assert {word_group_key(w) for w in ["yawa", "Yawaa!", "YAWWA", " yawa "]} == {"yawa"}
    assert word_group_key("buang") != word_group_key("yawa")


@pytest.mark.asyncio
async def test_counts_split_by_severity_and_variants_grouped(client, seeded):
    response = await client.get(URL, headers=auth_headers(seeded["alpha_counselor"]))
    assert response.status_code == 200, response.text
    body = response.json()
    words = _by_word(body)

    assert [item["word"] for item in body["words"]] == ["yawa", "buang", "gago"]
    assert words["yawa"] == {
        "word": "yawa",
        "count": 3,
        "low": 1,
        "medium": 1,
        "high": 1,
        "variants": ["yawa", "yawaa", "yawwa"],
    }
    assert words["buang"]["count"] == 2
    assert (words["buang"]["low"], words["buang"]["high"]) == (1, 1)
    assert words["gago"]["count"] == 1
    assert "bogo" not in words  # other school
    assert body["total_alerts"] == 5  # needs_review alert left out
    assert body["total_detections"] == 6


@pytest.mark.asyncio
async def test_review_alerts_only_on_request(client, seeded):
    headers = auth_headers(seeded["alpha_admin"])
    response = await client.get(URL, params={"include_review": "true"}, headers=headers)
    assert response.status_code == 200
    assert _by_word(response.json())["yawa"]["count"] == 4
    assert _by_word(response.json())["yawa"]["high"] == 2


@pytest.mark.asyncio
async def test_filters_classroom_severity_and_dates(client, seeded):
    headers = auth_headers(seeded["alpha_admin"])

    room = await client.get(URL, params={"classroom_id": str(seeded["a102"])}, headers=headers)
    assert [item["word"] for item in room.json()["words"]] == ["gago"]

    high = await client.get(URL, params={"severity": "HIGH"}, headers=headers)
    assert {w: i["count"] for w, i in _by_word(high.json()).items()} == {
        "yawa": 1,
        "buang": 1,
        "gago": 1,
    }

    january = await client.get(
        URL, params={"from": "2026-01-01", "to": "2026-01-31"}, headers=headers
    )
    assert [(i["word"], i["count"]) for i in january.json()["words"]] == [("buang", 1)]

    bad_severity = await client.get(URL, params={"severity": "EXTREME"}, headers=headers)
    assert bad_severity.status_code == 422
    reversed_range = await client.get(
        URL, params={"from": "2026-02-01", "to": "2026-01-01"}, headers=headers
    )
    assert reversed_range.status_code == 422


@pytest.mark.asyncio
async def test_teacher_sees_only_own_room(client, seeded):
    headers = auth_headers(seeded["alpha_staff"])
    response = await client.get(URL, headers=headers)
    assert response.status_code == 200
    words = _by_word(response.json())
    assert set(words) == {"yawa", "buang"}  # not A102's "gago"

    other_room = await client.get(
        URL, params={"classroom_id": str(seeded["a102"])}, headers=headers
    )
    assert other_room.status_code == 200
    assert other_room.json()["words"] == []
    assert other_room.json()["total_alerts"] == 0


@pytest.mark.asyncio
async def test_counselor_cannot_see_another_school(client, seeded):
    headers = auth_headers(seeded["alpha_counselor"])
    cross = await client.get(URL, params={"school_id": str(seeded["beta"])}, headers=headers)
    assert cross.status_code == 403

    cross_room = await client.get(
        URL, params={"classroom_id": str(seeded["b201"])}, headers=headers
    )
    assert cross_room.status_code == 200
    assert cross_room.json()["words"] == []

    beta = await client.get(URL, headers=auth_headers(seeded["beta_counselor"]))
    assert set(_by_word(beta.json())) == {"bogo", "yawa"}
    assert _by_word(beta.json())["yawa"]["count"] == 1
