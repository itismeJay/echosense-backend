"""GET /alerts/analytics/room-risk and the per-school risk thresholds (C3)."""

from datetime import date, datetime, timedelta, timezone

from zoneinfo import ZoneInfo

import pytest

from app.database import AsyncSessionLocal
from app.models.alert import Alert
from app.services.room_risk import risk_level, trend
from tests.conftest import auth_headers
from tests.test_multi_room_management import rooms  # noqa: F401

URL = "/alerts/analytics/room-risk"


def _alert(school, room, severity, days_ago, *, needs_review=False, action_needed=False):
    alert = Alert(
        school_id=school,
        classroom_id=room,
        severity=severity,
        confidence=0.9,
        duration=1.0,
        language="ceb",
        needs_review=needs_review,
        action_needed=action_needed,
    )
    alert.created_at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return alert


@pytest.fixture
async def seeded(rooms):  # noqa: F811
    a, a101, a102, b, b201 = (
        rooms["alpha"],
        rooms["a101"],
        rooms["a102"],
        rooms["beta"],
        rooms["b201"],
    )
    async with AsyncSessionLocal() as session:
        session.add_all(
            [
                # A101 now: 2 HIGH, 1 MEDIUM, 1 LOW = 9; previous week: 1 HIGH = 3
                _alert(a, a101, "HIGH", 1),
                _alert(a, a101, "HIGH", 2),
                _alert(a, a101, "MEDIUM", 3),
                _alert(a, a101, "LOW", 6),
                _alert(a, a101, "HIGH", 1, needs_review=True),
                _alert(a, a101, "HIGH", 10),
                # A102 now: 4 HIGH = 12
                *[_alert(a, a102, "HIGH", 2) for _ in range(4)],
                # B201: one LOW flagged action_needed
                _alert(b, b201, "LOW", 1, action_needed=True),
            ]
        )
        await session.commit()
    return rooms


def _rooms(body):
    return {item["classroom_name"]: item for item in body["rooms"]}


def test_level_and_trend_rules():
    assert risk_level(9, 0, 10, 25) == "normal"
    assert risk_level(10, 0, 10, 25) == "watch"
    assert risk_level(25, 0, 10, 25) == "action_needed"
    assert risk_level(1, 1, 10, 25) == "action_needed"
    assert trend(9, 3) == {
        "previous_score": 3,
        "change": 6,
        "change_percent": 200.0,
        "direction": "up",
    }
    assert trend(0, 0)["change_percent"] is None
    assert trend(1, 4)["direction"] == "down"


@pytest.mark.asyncio
async def test_counselor_sees_school_rooms_ranked(client, seeded):
    response = await client.get(URL, headers=auth_headers(seeded["alpha_counselor"]))
    assert response.status_code == 200, response.text
    body = response.json()
    assert [r["classroom_name"] for r in body["rooms"]] == ["Classroom A102", "Classroom A101"]
    assert body["weights"] == {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
    assert body["thresholds"] == {"watch": 10, "action_needed": 25, "per_days": 7}
    assert body["period_days"] == 7.0
    a101 = _rooms(body)["Classroom A101"]
    assert (a101["high"], a101["medium"], a101["low"], a101["total"]) == (2, 1, 1, 4)
    assert (a101["score"], a101["level"], a101["level_label"]) == (9, "normal", "Normal")
    assert a101["trend"] == {
        "previous_score": 3,
        "change": 6,
        "change_percent": 200.0,
        "direction": "up",
    }
    a102 = _rooms(body)["Classroom A102"]
    assert (a102["score"], a102["level"]) == (12, "watch")
    assert a102["trend"]["change_percent"] is None
    assert a102["open"] == 4 and a102["acknowledged"] == 0


@pytest.mark.asyncio
async def test_action_needed_alert_forces_level(client, seeded):
    response = await client.get(URL, headers=auth_headers(seeded["beta_counselor"]))
    [b201] = response.json()["rooms"]
    assert (b201["score"], b201["action_needed"], b201["level"]) == (1, 1, "action_needed")


@pytest.mark.asyncio
async def test_teacher_sees_only_own_room(client, seeded):
    headers = auth_headers(seeded["alpha_staff"])
    response = await client.get(URL, headers=headers)
    assert [r["classroom_name"] for r in response.json()["rooms"]] == ["Classroom A101"]
    other = await client.get(URL, params={"classroom_id": str(seeded["a102"])}, headers=headers)
    assert other.status_code == 403
    own = await client.get(URL, params={"classroom_id": str(seeded["a101"])}, headers=headers)
    assert own.status_code == 200 and own.json()["rooms"][0]["score"] == 9


@pytest.mark.asyncio
async def test_never_across_schools(client, seeded):
    headers = auth_headers(seeded["alpha_counselor"])
    room = await client.get(URL, params={"classroom_id": str(seeded["b201"])}, headers=headers)
    school = await client.get(URL, params={"school_id": str(seeded["beta"])}, headers=headers)
    assert (room.status_code, school.status_code) == (403, 403)
    admin = await client.get(URL, headers=auth_headers(seeded["alpha_admin"]))
    assert "Classroom B201" not in _rooms(admin.json())


@pytest.mark.asyncio
async def test_custom_period_scales_thresholds_and_validates(client, seeded):
    headers = auth_headers(seeded["alpha_admin"])
    today = datetime.now(ZoneInfo("Asia/Manila")).date()
    response = await client.get(
        URL,
        params={"from": (today - timedelta(days=13)).isoformat(), "to": today.isoformat()},
        headers=headers,
    )
    a101 = _rooms(response.json())["Classroom A101"]
    assert response.json()["period_days"] == 14.0
    assert (a101["score"], a101["watch_threshold"], a101["action_threshold"]) == (12, 20.0, 50.0)
    assert a101["level"] == "normal"

    bad = await client.get(URL, params={"from": "2026-02-01", "to": "2026-01-01"}, headers=headers)
    assert bad.status_code == 422
    junk = await client.get(URL, params={"from": "yesterday"}, headers=headers)
    assert junk.status_code == 422
    assert isinstance(date.fromisoformat(response.json()["from"][:10]), date)


@pytest.mark.asyncio
async def test_counselor_and_admin_edit_thresholds(client, seeded):
    counselor = auth_headers(seeded["alpha_counselor"])
    read = await client.get("/school-settings", headers=counselor)
    assert read.status_code == 200
    assert read.json()["risk_thresholds"] == {"watch": 10, "action_needed": 25}

    changed = await client.patch(
        "/school-settings",
        json={"risk_thresholds": {"watch": 5, "action_needed": 9}},
        headers=counselor,
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["risk_thresholds"] == {"watch": 5, "action_needed": 9}

    levels = _rooms((await client.get(URL, headers=counselor)).json())
    assert levels["Classroom A101"]["level"] == "action_needed"  # 9 >= 9
    assert levels["Classroom A102"]["level"] == "action_needed"

    other_field = await client.patch(
        "/school-settings",
        json={"risk_thresholds": {"watch": 5, "action_needed": 9}, "sensitivity": "strict"},
        headers=counselor,
    )
    assert other_field.status_code == 403
    reversed_ = await client.patch(
        "/school-settings",
        json={"risk_thresholds": {"watch": 9, "action_needed": 9}},
        headers=auth_headers(seeded["alpha_admin"]),
    )
    assert reversed_.status_code == 422
    admin = await client.patch(
        "/school-settings",
        json={"risk_thresholds": {"watch": 12, "action_needed": 30}},
        headers=auth_headers(seeded["alpha_admin"]),
    )
    assert admin.json()["risk_thresholds"] == {"watch": 12, "action_needed": 30}
    staff = await client.patch(
        "/school-settings",
        json={"risk_thresholds": {"watch": 1, "action_needed": 2}},
        headers=auth_headers(seeded["alpha_staff"]),
    )
    assert staff.status_code == 403
    beta = await client.get("/school-settings", headers=auth_headers(seeded["beta_counselor"]))
    assert beta.json()["risk_thresholds"] == {"watch": 10, "action_needed": 25}
