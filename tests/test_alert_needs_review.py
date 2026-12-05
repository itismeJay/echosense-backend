"""needs_review alerts: stored and listed for review, never pushed."""

import pytest
from pydantic import ValidationError

from app.database import AsyncSessionLocal
from app.models.alert import Alert
from app.routers.alerts import alert_request_fingerprint
from app.schemas.alert import AlertCreate
from tests.conftest import auth_headers, finalized_alert_fields


def _payload(severity="high", *, needs_review=None, marker=False) -> dict:
    payload = finalized_alert_fields()
    payload.update(
        {
            "severity": severity,
            "confidence": 0.9,
            "duration": 1.0,
            "location": "Room 101",
            "transcribed_text": "Synthetic finalized transcript.",
        }
    )
    if needs_review is not None:
        payload["needs_review"] = needs_review
    if marker:
        payload["severity_evidence"] = {
            "level": severity.upper(),
            "reasons": ["synthetic"],
            "supporting_evidence": ["needs_review:true"],
        }
    return payload


async def _stored(alert_id: int) -> Alert:
    async with AsyncSessionLocal() as session:
        return await session.get(Alert, alert_id)


def test_schema_defaults_to_false_and_accepts_both_forms():
    assert AlertCreate(**_payload()).needs_review is False
    assert AlertCreate(**_payload(needs_review=True)).needs_review is True
    assert AlertCreate(**_payload(marker=True)).needs_review is True
    with pytest.raises(ValidationError):
        AlertCreate(**_payload(needs_review="maybe"))


def test_fingerprint_unchanged_when_needs_review_is_false():
    plain = AlertCreate(**_payload())
    explicit_false = AlertCreate(
        **{**_payload(), "event_id": str(plain.event_id)}, needs_review=False
    )
    flagged = AlertCreate(**{**_payload(), "event_id": str(plain.event_id)}, needs_review=True)
    assert alert_request_fingerprint(plain) == alert_request_fingerprint(explicit_false)
    assert alert_request_fingerprint(plain) != alert_request_fingerprint(flagged)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs", [{"needs_review": True}, {"marker": True}], ids=["field", "legacy_marker"]
)
async def test_needs_review_alert_is_stored_but_never_pushed(
    client, prevent_external_notifications, kwargs
):
    response = await client.post("/alerts/", json=_payload("high", **kwargs))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["needs_review"] is True
    assert body["push_status"] == "skipped"
    stored = await _stored(body["id"])
    assert stored.needs_review is True
    assert stored.push_last_error == "needs_review"
    prevent_external_notifications.assert_not_awaited()


@pytest.mark.asyncio
async def test_normal_alert_still_pushes_and_reports_false(client, prevent_external_notifications):
    response = await client.post("/alerts/", json=_payload("high"))

    assert response.status_code == 200
    assert response.json()["needs_review"] is False
    assert prevent_external_notifications.await_count == 1


@pytest.mark.asyncio
async def test_list_and_detail_return_and_filter_needs_review(client, org_identities):
    flagged = (await client.post("/alerts/", json=_payload(needs_review=True))).json()["id"]
    normal = (await client.post("/alerts/", json=_payload())).json()["id"]
    headers = auth_headers(org_identities["counselor_a"])

    every = await client.get("/alerts/", headers=headers)
    only_flagged = await client.get("/alerts/?needs_review=true", headers=headers)
    only_normal = await client.get("/alerts/?needs_review=false", headers=headers)
    detail = await client.get(f"/alerts/{flagged}", headers=headers)

    assert {a["id"]: a["needs_review"] for a in every.json()} == {flagged: True, normal: False}
    assert [a["id"] for a in only_flagged.json()] == [flagged]
    assert [a["id"] for a in only_normal.json()] == [normal]
    assert detail.status_code == 200
    assert detail.json()["needs_review"] is True
