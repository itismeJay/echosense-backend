# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""Panel revisions (B1): action_needed, adviser/counselor visibility and push,
and who acknowledged an alert."""

from uuid import UUID

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.user import User
from tests.conftest import auth_headers
from tests.test_multi_room_management import _alert_payload, rooms  # noqa: F401
from tests.test_room_alerts import TOKENS, school  # noqa: F401

BETA_COUNSELOR_TOKEN = "ExponentPushToken[beta-counselor]"
BETA_TEACHER_TOKEN = "ExponentPushToken[beta-teacher]"


def _payload(code: str, severity: str = "MEDIUM", supporting=None, **overrides) -> dict:
    payload = _alert_payload(code, severity=severity, **overrides)
    if supporting is not None:
        payload["severity_evidence"] = {
            "level": severity,
            "reasons": ["synthetic_reason"],
            "supporting_evidence": supporting,
        }
    return payload


async def _device(client, admin, code: str, classroom_id: UUID) -> dict:
    created = await client.post(
        "/devices",
        json={"device_code": code, "display_name": code, "classroom_id": str(classroom_id)},
        headers=auth_headers(admin),
    )
    assert created.status_code == 201, created.text
    return {
        "X-EchoSense-Device-Id": code,
        "X-EchoSense-Device-Key": created.json()["device_key"],
    }


async def _send(edge_client, device_headers, payload):
    return await edge_client.post("/alerts/", json=payload, headers=device_headers)


async def _beta_tokens(context) -> None:
    async with AsyncSessionLocal() as session:
        (await session.get(User, context["beta_counselor"]["id"])).push_token = BETA_COUNSELOR_TOKEN
        (await session.get(User, context["beta_staff"]["id"])).push_token = BETA_TEACHER_TOKEN
        await session.commit()


async def _ids(client, identity, **params) -> set[int]:
    response = await client.get("/alerts/", params=params, headers=auth_headers(identity))
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()}


# --- 1. action_needed ---------------------------------------------------------------


async def test_action_needed_is_stored_returned_and_filterable(
    client, unauthenticated_edge_client, school
):
    device = await _device(client, school["alpha_admin"], "pi-act", school["a101"])
    flagged = await _send(
        unauthenticated_edge_client,
        device,
        _payload("pi-act", "HIGH", action_needed=True, action_needed_reason="threat words"),
    )
    plain = await _send(unauthenticated_edge_client, device, _payload("pi-act"))

    assert flagged.status_code == plain.status_code == 200, flagged.text
    assert flagged.json()["action_needed"] is True
    assert flagged.json()["action_needed_reason"] == "threat words"
    assert plain.json()["action_needed"] is False
    assert plain.json()["action_needed_reason"] is None
    admin = school["alpha_admin"]
    assert await _ids(client, admin, action_needed="true") == {flagged.json()["id"]}
    assert await _ids(client, admin, action_needed="false") == {plain.json()["id"]}


async def test_action_needed_is_read_from_supporting_evidence(
    client, unauthenticated_edge_client, school
):
    device = await _device(client, school["alpha_admin"], "pi-mark", school["a101"])
    payload = _payload(
        "pi-mark",
        "HIGH",
        supporting=["action_needed:true", "action_needed_reason:repeated HIGH x3 in 10 min"],
    )
    first = await _send(unauthenticated_edge_client, device, payload)
    retry = await _send(unauthenticated_edge_client, device, payload)

    assert first.status_code == 200, first.text
    assert first.json()["action_needed"] is True
    assert first.json()["action_needed_reason"] == "repeated HIGH x3 in 10 min"
    # The same request again is the same alert, not a payload conflict.
    assert retry.status_code == 200 and retry.json()["id"] == first.json()["id"]


async def test_action_needed_reason_is_limited_to_200_characters(
    client, unauthenticated_edge_client, school
):
    device = await _device(client, school["alpha_admin"], "pi-long", school["a101"])
    response = await _send(
        unauthenticated_edge_client,
        device,
        _payload("pi-long", action_needed=True, action_needed_reason="x" * 201),
    )

    assert response.status_code == 422


# --- 2. visibility ------------------------------------------------------------------


async def test_adviser_and_counselor_see_every_alert_of_the_room_but_not_beyond(
    client, unauthenticated_edge_client, school
):
    a101 = await _device(client, school["alpha_admin"], "pi-v101", school["a101"])
    a102 = await _device(client, school["alpha_admin"], "pi-v102", school["a102"])
    b201 = await _device(client, school["beta_admin"], "pi-v201", school["b201"])
    ids = {}
    for key, device, code, payload_args in (
        ("low", a101, "pi-v101", {"severity": "LOW"}),
        ("review", a101, "pi-v101", {"severity": "MEDIUM", "needs_review": True}),
        ("high", a101, "pi-v101", {"severity": "HIGH"}),
        ("other_room", a102, "pi-v102", {"severity": "HIGH"}),
        ("other_school", b201, "pi-v201", {"severity": "HIGH"}),
    ):
        severity = payload_args.pop("severity")
        response = await _send(
            unauthenticated_edge_client, device, _payload(code, severity, **payload_args)
        )
        assert response.status_code == 200, response.text
        ids[key] = response.json()["id"]
    own_room = {ids["low"], ids["review"], ids["high"]}

    # The adviser: all of their room's alerts (LOW, needs_review, HIGH), no other room.
    assert await _ids(client, school["alpha_staff"]) == own_room
    other = await client.get(
        f"/alerts/{ids['other_room']}", headers=auth_headers(school["alpha_staff"])
    )
    assert other.status_code == 404
    # The counselor: every room of their school, never another school.
    assert await _ids(client, school["alpha_counselor"]) == own_room | {ids["other_room"]}
    foreign = await client.get(
        f"/alerts/{ids['other_school']}", headers=auth_headers(school["alpha_counselor"])
    )
    assert foreign.status_code == 404
    cross = await client.get(
        "/alerts/",
        params={"school_id": str(school["beta"])},
        headers=auth_headers(school["alpha_counselor"]),
    )
    assert cross.status_code == 403

    # Report data follows the same scope.
    def total(response):
        assert response.status_code == 200, response.text
        return response.json()["total_alerts"]

    staff_headers = auth_headers(school["alpha_staff"])
    counselor_headers = auth_headers(school["alpha_counselor"])
    path = "/alerts/analytics/categories"
    assert total(await client.get(path, headers=staff_headers)) == 3
    assert (
        total(
            await client.get(
                path, params={"classroom_id": str(school["a102"])}, headers=staff_headers
            )
        )
        == 0
    )
    assert total(await client.get(path, headers=counselor_headers)) == 4
    assert (
        total(
            await client.get(
                path, params={"classroom_id": str(school["a102"])}, headers=counselor_headers
            )
        )
        == 1
    )
    summary = await client.get("/alerts/analytics/summary", headers=staff_headers)
    assert summary.json()["all_time"]["total"] == 3
    foreign_report = await client.get(
        path, params={"school_id": str(school["beta"])}, headers=counselor_headers
    )
    assert foreign_report.status_code == 403


# --- 3. push ------------------------------------------------------------------------


async def _pushed(edge_client, device, payload, push_mock):
    push_mock.reset_mock()
    response = await _send(edge_client, device, payload)
    assert response.status_code == 200, response.text
    if not push_mock.called:
        return response.json(), None
    return response.json(), set(push_mock.call_args.args[0])


async def test_push_routing_by_level(
    client, unauthenticated_edge_client, school, prevent_external_notifications
):
    await _beta_tokens(school)
    device = await _device(client, school["alpha_admin"], "pi-push", school["a101"])
    send = prevent_external_notifications
    edge = unauthenticated_edge_client
    adviser = {TOKENS["alpha_staff"]}
    adviser_and_counselor = adviser | {TOKENS["alpha_counselor"]}

    _, high = await _pushed(edge, device, _payload("pi-push", "HIGH"), send)
    _, medium = await _pushed(edge, device, _payload("pi-push", "MEDIUM"), send)
    _, action = await _pushed(edge, device, _payload("pi-push", "MEDIUM", action_needed=True), send)
    low, low_push = await _pushed(edge, device, _payload("pi-push", "LOW"), send)
    review, review_push = await _pushed(
        edge, device, _payload("pi-push", "HIGH", needs_review=True), send
    )

    assert high == adviser_and_counselor
    assert medium == adviser
    assert action == adviser_and_counselor
    # LOW goes to the adviser only, and only when they turned notify_low on (default off).
    assert not low_push
    assert review_push is None and review["push_status"] == "skipped"
    # Never the admin, another room's teacher, or another school.
    for pushed in (high, medium, action):
        assert not pushed & {
            TOKENS["alpha_admin"],
            TOKENS["room_b_teacher"],
            TOKENS["unassigned_teacher"],
            BETA_COUNSELOR_TOKEN,
            BETA_TEACHER_TOKEN,
        }


async def test_school_push_levels_do_not_push_low_to_anyone(
    client, unauthenticated_edge_client, school, prevent_external_notifications
):
    """The old school-wide LOW switch is ignored; per-user notify_low decides."""

    enabled = await client.patch(
        "/school-settings",
        json={"push_levels": ["HIGH", "MEDIUM", "LOW"]},
        headers=auth_headers(school["alpha_admin"]),
    )
    device = await _device(client, school["alpha_admin"], "pi-low", school["a101"])
    _, pushed = await _pushed(
        unauthenticated_edge_client,
        device,
        _payload("pi-low", "LOW"),
        prevent_external_notifications,
    )

    assert enabled.status_code == 200, enabled.text
    assert not pushed


# --- 4. acknowledged by ---------------------------------------------------------------


async def test_acknowledged_by_is_recorded_shared_and_audited(
    client, unauthenticated_edge_client, school
):
    device = await _device(client, school["alpha_admin"], "pi-ack", school["a101"])
    created = await _send(unauthenticated_edge_client, device, _payload("pi-ack", "HIGH"))
    alert_id = created.json()["id"]
    assert created.json()["acknowledged_by"] is None
    assert created.json()["acknowledged_at"] is None

    # A teacher of another room cannot see it, so cannot acknowledge it.
    denied = await client.post(
        f"/alerts/{alert_id}/review",
        json={"status": "reviewed"},
        headers=auth_headers(school["room_b_teacher"]),
    )
    assert denied.status_code == 404

    acked = await client.post(
        f"/alerts/{alert_id}/review",
        json={"status": "reviewed"},
        headers=auth_headers(school["alpha_staff"]),
    )
    assert acked.status_code == 200, acked.text
    by = acked.json()["acknowledged_by"]
    assert by == {
        "id": school["alpha_staff"]["id"],
        "name": "alpha-staff@school.test",
        "role": "staff",
    }
    first_at = acked.json()["acknowledged_at"]
    assert first_at is not None

    # Everyone who can see the alert sees who acknowledged it.
    for viewer in ("alpha_counselor", "alpha_admin"):
        seen = await client.get(f"/alerts/{alert_id}", headers=auth_headers(school[viewer]))
        assert seen.json()["acknowledged_by"] == by
        assert seen.json()["acknowledged_at"] == first_at

    # Resolving later keeps the first acknowledger; back to active clears it.
    resolved = await client.post(
        f"/alerts/{alert_id}/review",
        json={"status": "resolved"},
        headers=auth_headers(school["alpha_counselor"]),
    )
    assert resolved.json()["acknowledged_by"] == by
    reopened = await client.post(
        f"/alerts/{alert_id}/review",
        json={"status": "active"},
        headers=auth_headers(school["alpha_counselor"]),
    )
    assert reopened.json()["acknowledged_by"] is None
    assert reopened.json()["acknowledged_at"] is None
    again = await client.post(
        f"/alerts/{alert_id}/review",
        json={"status": "reviewed"},
        headers=auth_headers(school["alpha_counselor"]),
    )
    assert again.json()["acknowledged_by"]["role"] == "counselor"

    async with AsyncSessionLocal() as session:
        events = (
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.action_done == "REVIEW_ALERT")
                .where(AuditLog.affected_item_id == str(alert_id))
                .order_by(AuditLog.id)
            )
        ).all()
    assert [event.extra_details["acknowledged"] for event in events] == [True, False, False, True]


async def test_another_school_cannot_acknowledge(client, unauthenticated_edge_client, school):
    device = await _device(client, school["alpha_admin"], "pi-ack2", school["a101"])
    created = await _send(unauthenticated_edge_client, device, _payload("pi-ack2"))
    response = await client.post(
        f"/alerts/{created.json()['id']}/review",
        json={"status": "reviewed"},
        headers=auth_headers(school["beta_counselor"]),
    )

    assert response.status_code == 404
