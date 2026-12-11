"""POST /alerts/{event_id}/update: the same device adds to an incident it already reported."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.database import AsyncSessionLocal
from app.models.alert import Alert, AlertUpdateRecord
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.edge_device import EdgeDevice
from app.services import background
from app.services.notification_service import hub
from tests.conftest import pwd_context
from tests.test_alert_severity_contract import _payload


async def _create(client, severity="MEDIUM", **overrides):
    payload = _payload(
        severity,
        matched_terms=[{"term": "bobo", "match_type": "exact"}],
        **overrides,
    )
    response = await client.post("/alerts/", json=payload)
    assert response.status_code == 200, response.text
    return payload["event_id"]


def _body(**overrides):
    body = {
        "added_terms": [],
        "occurrence_count": 2,
        "observed_at": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
    }
    body.update(overrides)
    return body


async def _update(client, event_id, body, update_id="u-1", headers=None):
    return await client.post(
        f"/alerts/{event_id}/update",
        json=body,
        headers={"Update-Id": update_id, **(headers or {})},
    )


async def _alert(event_id) -> Alert:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(Alert).where(Alert.event_id == event_id))).scalar_one()


@pytest.mark.asyncio
async def test_update_merges_terms_and_evidence_and_sets_count(client):
    event_id = await _create(client)

    response = await _update(
        client,
        event_id,
        _body(
            added_terms=[
                {"term": "bobo", "match_type": "exact"},
                {"term": "tanga", "match_type": "fuzzy"},
            ],
            added_evidence=[{"term": "tanga", "count": 1}],
            occurrence_count=3,
            reason="repeated insult",
        ),
    )

    assert response.status_code == 200, response.text
    data = response.json()
    texts = sorted(t["term"] for t in data["matched_terms"] + data["unlisted_terms"])
    assert texts == ["bobo", "tanga"]
    assert data["occurrence_count"] == 3
    assert data["update_reason"] == "repeated insult"
    assert data["updated_at"] is not None
    assert {"term": "tanga", "count": 1} in data["monitored_word_occurrences"]

    # A later update sets (not adds to) the count.
    response = await _update(client, event_id, _body(occurrence_count=5), update_id="u-2")
    assert response.json()["occurrence_count"] == 5


@pytest.mark.asyncio
async def test_severity_is_raised_but_never_lowered(client):
    event_id = await _create(client, "MEDIUM")

    lowered = await _update(client, event_id, _body(severity="LOW"), update_id="a")
    assert lowered.status_code == 200
    assert lowered.json()["severity_level"] == "MEDIUM"

    raised = await _update(client, event_id, _body(severity="high"), update_id="b")
    assert raised.json()["severity_level"] == "HIGH"

    lowered_again = await _update(client, event_id, _body(severity="MEDIUM"), update_id="c")
    assert lowered_again.json()["severity_level"] == "HIGH"
    assert (await _alert(event_id)).severity == "HIGH"


@pytest.mark.asyncio
async def test_update_from_another_device_is_404(client):
    event_id = await _create(client)
    async with AsyncSessionLocal() as db:
        classroom = await db.scalar(select(Classroom))
        other_room = Classroom(school_id=classroom.school_id, name="Other Room")
        db.add(other_room)
        await db.flush()
        db.add(
            EdgeDevice(
                device_code="other-test-pi",
                display_name="Other Device",
                school_id=classroom.school_id,
                classroom_id=other_room.id,
                api_key_hash=pwd_context.hash("other-device-key-for-tests"),
            )
        )
        await db.commit()

    response = await _update(
        client,
        event_id,
        _body(severity="HIGH", occurrence_count=9),
        headers={
            "Update-Id": "x",
            "X-EchoSense-Device-Id": "other-test-pi",
            "X-EchoSense-Device-Key": "other-device-key-for-tests",
        },
    )

    assert response.status_code == 404
    alert = await _alert(event_id)
    assert alert.severity == "MEDIUM" and alert.occurrence_count is None


@pytest.mark.asyncio
async def test_unknown_event_is_404_and_update_id_is_required(client):
    missing = await _update(client, "00000000-0000-4000-8000-000000000000", _body())
    assert missing.status_code == 404

    event_id = await _create(client)
    no_header = await client.post(f"/alerts/{event_id}/update", json=_body())
    assert no_header.status_code == 422


@pytest.mark.asyncio
async def test_repeated_update_id_is_ignored(client, prevent_external_notifications):
    event_id = await _create(client, "LOW")
    prevent_external_notifications.reset_mock()

    first = await _update(client, event_id, _body(severity="HIGH", occurrence_count=2))
    retry = await _update(
        client,
        event_id,
        _body(
            severity="HIGH",
            occurrence_count=7,
            added_terms=[{"term": "ulol", "match_type": "exact"}],
        ),
    )

    assert first.status_code == retry.status_code == 200
    assert retry.json()["occurrence_count"] == 2
    assert all(t["term"] != "ulol" for t in retry.json()["unlisted_terms"])
    assert prevent_external_notifications.await_count == 1
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(func.count(AlertUpdateRecord.id))) == 1
        logged = await db.scalar(
            select(func.count(AuditLog.id)).where(AuditLog.action_done == "UPDATE_ALERT")
        )
    assert logged == 1


@pytest.mark.asyncio
async def test_push_only_when_severity_increases(client, prevent_external_notifications):
    event_id = await _create(client, "MEDIUM")
    prevent_external_notifications.reset_mock()

    await _update(client, event_id, _body(occurrence_count=2), update_id="same")
    await _update(client, event_id, _body(severity="LOW"), update_id="lower")
    await _update(client, event_id, _body(severity="MEDIUM"), update_id="equal")
    prevent_external_notifications.assert_not_awaited()

    await _update(client, event_id, _body(severity="HIGH"), update_id="raise")
    prevent_external_notifications.assert_awaited_once()
    assert prevent_external_notifications.await_args.args[2] == "HIGH"


@pytest.mark.asyncio
async def test_needs_review_alert_is_never_pushed_on_increase(
    client, prevent_external_notifications
):
    event_id = await _create(client, "LOW", needs_review=True)
    prevent_external_notifications.reset_mock()

    response = await _update(client, event_id, _body(severity="HIGH"))

    assert response.json()["severity_level"] == "HIGH"
    prevent_external_notifications.assert_not_awaited()


@pytest.mark.asyncio
async def test_alert_updated_sse_event_reaches_viewers(client, identities):
    event_id = await _create(client, "LOW")
    queues = {role: hub.subscribe(identities[role]["id"]) for role in identities}
    try:
        response = await _update(client, event_id, _body(severity="MEDIUM", occurrence_count=4))
        assert response.status_code == 200
        for role, queue in queues.items():
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
            updates = [data for name, data in events if name == "alert.updated"]
            assert len(updates) == 1, role
            assert updates[0]["event_id"] == event_id
            assert updates[0]["severity_level"] == "MEDIUM"
            assert updates[0]["occurrence_count"] == 4
    finally:
        for role, queue in queues.items():
            hub.unsubscribe(identities[role]["id"], queue)


@pytest.mark.asyncio
async def test_update_answers_before_background_work(client, monkeypatch):
    event_id = await _create(client)
    release = asyncio.Event()

    async def slow(*args, **kwargs):
        await release.wait()

    monkeypatch.setattr("app.routers.alerts.deliver_alert_update", slow)
    client.drain_background = False

    response = await asyncio.wait_for(_update(client, event_id, _body(severity="HIGH")), 2)

    assert response.status_code == 200
    assert background.pending_count() >= 1
    release.set()
    await background.drain()


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["Update-Id", "X-EchoSense-Update-Id", "Idempotency-Key"])
async def test_each_update_id_header_is_accepted_and_deduplicated(client, header):
    event_id = await _create(client)

    first = await client.post(
        f"/alerts/{event_id}/update", json=_body(occurrence_count=2), headers={header: "h-1"}
    )
    retry = await client.post(
        f"/alerts/{event_id}/update", json=_body(occurrence_count=8), headers={header: "h-1"}
    )

    assert first.status_code == retry.status_code == 200
    assert retry.json()["occurrence_count"] == 2
    async with AsyncSessionLocal() as db:
        stored = (await db.execute(select(AlertUpdateRecord.update_id))).scalars().all()
    assert stored == ["h-1"]


@pytest.mark.asyncio
async def test_first_present_update_id_header_wins(client):
    event_id = await _create(client)

    response = await client.post(
        f"/alerts/{event_id}/update",
        json=_body(),
        headers={"X-EchoSense-Update-Id": "second", "Idempotency-Key": "third"},
    )

    assert response.status_code == 200
    async with AsyncSessionLocal() as db:
        stored = (await db.execute(select(AlertUpdateRecord.update_id))).scalars().all()
    assert stored == ["second"]
