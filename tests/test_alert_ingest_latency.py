"""POST /alerts/ answers right after storing the alert; delivery runs in the background."""

import asyncio
import time
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.database import AsyncSessionLocal
from app.models.alert import Alert
from app.services import background
from tests.test_alert_severity_contract import _payload


async def _alert_count(event_id: str) -> int:
    async with AsyncSessionLocal() as db:
        return await db.scalar(select(func.count(Alert.id)).where(Alert.event_id == event_id))


async def _push_status(event_id: str) -> tuple[str, str | None]:
    async with AsyncSessionLocal() as db:
        alert = (await db.execute(select(Alert).where(Alert.event_id == event_id))).scalar_one()
        return alert.push_status, alert.push_last_error


@pytest.mark.asyncio
async def test_alert_returns_without_awaiting_background_delivery(client, monkeypatch):
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow_delivery(alert_id):
        started.set()
        await release.wait()

    monkeypatch.setattr("app.routers.alerts.deliver_new_alert", slow_delivery)
    client.drain_background = False
    payload = _payload("HIGH")

    began = time.perf_counter()
    response = await client.post("/alerts/", json=payload)
    elapsed = time.perf_counter() - began

    assert response.status_code == 200
    assert response.json()["push_status"] == "pending"
    assert elapsed < 1.0
    assert await _alert_count(payload["event_id"]) == 1
    await asyncio.wait_for(started.wait(), timeout=2)
    assert background.pending_count() >= 1

    release.set()
    await background.drain()
    assert background.pending_count() == 0


@pytest.mark.asyncio
async def test_same_idempotency_key_twice_creates_one_alert(client, prevent_external_notifications):
    event_id = str(uuid4())
    payload = _payload("HIGH", event_id=event_id)

    first = await client.post("/alerts/", json=payload)
    retry = await client.post("/alerts/", json=payload, headers={"Idempotency-Key": event_id})

    assert first.status_code == retry.status_code == 200
    assert first.json()["id"] == retry.json()["id"]
    assert await _alert_count(event_id) == 1
    prevent_external_notifications.assert_awaited_once()


@pytest.mark.asyncio
async def test_background_failure_does_not_fail_request(client, monkeypatch, caplog):
    async def broken_school_settings(*args, **kwargs):
        raise RuntimeError("simulated outage")

    monkeypatch.setattr("app.routers.alerts.get_school_settings", broken_school_settings)
    payload = _payload("HIGH")

    with caplog.at_level("ERROR"):
        response = await client.post("/alerts/", json=payload)

    assert response.status_code == 200
    assert await _alert_count(payload["event_id"]) == 1
    assert await _push_status(payload["event_id"]) == ("failed", "delivery_error")
    assert "[ALERT_DELIVERY]" in caplog.text


@pytest.mark.asyncio
async def test_needs_review_alert_is_skipped_without_background_work(client, monkeypatch):
    called = []

    async def delivery(alert_id):
        called.append(alert_id)

    monkeypatch.setattr("app.routers.alerts.deliver_new_alert", delivery)
    payload = _payload("LOW", needs_review=True)

    response = await client.post("/alerts/", json=payload)

    assert response.status_code == 200
    assert response.json()["push_status"] == "skipped"
    assert called == []


@pytest.mark.asyncio
async def test_health_db_runs_select_one(client):
    response = await client.get("/health/db")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
