# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""Per-user notification settings: GET/PATCH /me/notification-settings, push filtering
and the 'nobody will be notified of threats' warning."""

import pytest
from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.user import User
from tests.conftest import auth_headers
from tests.test_multi_room_management import rooms  # noqa: F401
from tests.test_panel_revisions import (
    BETA_COUNSELOR_TOKEN,
    BETA_TEACHER_TOKEN,
    _beta_tokens,
    _device,
    _payload,
    _pushed,
)
from tests.test_room_alerts import TOKENS, school  # noqa: F401

PATH = "/me/notification-settings"
DEFAULTS = {"notify_low": False, "notify_medium": True, "notify_high": True}
ROLE_DEFAULTS = {
    "alpha_staff": DEFAULTS,
    "alpha_counselor": {"notify_low": False, "notify_medium": False, "notify_high": True},
    "alpha_admin": {"notify_low": False, "notify_medium": False, "notify_high": False},
}


async def _set(client, identity, **values):
    response = await client.patch(PATH, json=values, headers=auth_headers(identity))
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("who", ["alpha_admin", "alpha_counselor", "alpha_staff"])
async def test_defaults_for_every_role(client, school, who):
    response = await client.get(PATH, headers=auth_headers(school[who]))

    assert response.status_code == 200, response.text
    assert response.json() == ROLE_DEFAULTS[who]


async def test_users_created_through_the_api_get_their_role_defaults(client, school):
    for role in ("staff", "counselor", "admin"):
        created = await client.post(
            "/users/",
            json={
                "email": f"new-{role}@school.test",
                "password": "Synthetic-Pass-123",
                "role": role,
            },
            headers=auth_headers(school["alpha_admin"]),
        )
        assert created.status_code == 201, created.text
        async with AsyncSessionLocal() as session:
            user = await session.get(User, int(created.json()["id"]))
        assert {k: getattr(user, k) for k in DEFAULTS} == ROLE_DEFAULTS[
            {"staff": "alpha_staff", "counselor": "alpha_counselor", "admin": "alpha_admin"}[role]
        ]


async def test_patch_changes_only_own_settings_and_is_audited(client, school):
    updated = await _set(client, school["alpha_staff"], notify_low=True, notify_high=False)
    other = await client.get(PATH, headers=auth_headers(school["alpha_counselor"]))
    again = await client.get(PATH, headers=auth_headers(school["alpha_staff"]))

    assert updated == {"notify_low": True, "notify_medium": True, "notify_high": False}
    assert again.json() == updated
    assert other.json() == ROLE_DEFAULTS["alpha_counselor"]
    async with AsyncSessionLocal() as session:
        event = (
            await session.execute(
                select(AuditLog).where(AuditLog.affected_item_name == "Notification settings")
            )
        ).scalar_one()
    assert event.extra_details["changed_fields"] == ["notify_high", "notify_low"]
    assert event.extra_details["new_values"] == {"notify_high": False, "notify_low": True}


async def test_no_way_to_edit_someone_else(client, school):
    foreign = await client.patch(
        PATH,
        json={"notify_high": False, "user_id": school["alpha_counselor"]["id"]},
        headers=auth_headers(school["alpha_admin"]),
    )
    anonymous = await client.patch(PATH, json={"notify_high": False})
    counselor = await client.get(PATH, headers=auth_headers(school["alpha_counselor"]))

    assert foreign.status_code == 422
    assert anonymous.status_code == 401
    assert counselor.json() == ROLE_DEFAULTS["alpha_counselor"]


async def _routed(client, edge, school, push, code, severity, **extra):
    device = await _device(client, school["alpha_admin"], code, school["a101"])
    _, pushed = await _pushed(edge, device, _payload(code, severity, **extra), push)
    return pushed or set()


async def test_each_toggle_changes_who_is_pushed(
    client, unauthenticated_edge_client, school, prevent_external_notifications
):
    edge, push = unauthenticated_edge_client, prevent_external_notifications
    adviser, counselor = TOKENS["alpha_staff"], TOKENS["alpha_counselor"]
    admin = TOKENS["alpha_admin"]
    other_room = {TOKENS["room_b_teacher"], TOKENS["unassigned_teacher"]}

    async def routed(code, severity, **extra):
        pushed = await _routed(client, edge, school, push, code, severity, **extra)
        assert not pushed & other_room  # never another room's teacher
        return pushed

    # Role defaults: LOW nobody, MEDIUM adviser, HIGH adviser + counselor, admin nothing.
    assert await routed("pi-t1", "LOW") == set()
    assert await routed("pi-t2", "MEDIUM") == {adviser}
    assert await routed("pi-t3", "HIGH") == {adviser, counselor}

    # LOW on for the adviser and the counselor.
    await _set(client, school["alpha_staff"], notify_low=True)
    await _set(client, school["alpha_counselor"], notify_low=True)
    assert await routed("pi-t4", "LOW") == {adviser, counselor}

    # Counselor MEDIUM on, adviser MEDIUM off.
    await _set(client, school["alpha_counselor"], notify_medium=True)
    await _set(client, school["alpha_staff"], notify_medium=False)
    assert await routed("pi-t5", "MEDIUM") == {counselor}

    # Counselor HIGH off: HIGH and action_needed reach only the adviser.
    await _set(client, school["alpha_counselor"], notify_high=False)
    assert await routed("pi-t6", "HIGH") == {adviser}
    assert await routed("pi-t7", "MEDIUM", action_needed=True) == {adviser}

    # Admin turns each level on: pushed for any room of the school.
    await _set(client, school["alpha_admin"], notify_low=True)
    assert await routed("pi-t8", "LOW") == {adviser, counselor, admin}
    await _set(client, school["alpha_admin"], notify_medium=True, notify_high=True)
    assert admin in await routed("pi-t9", "MEDIUM")
    assert admin in await routed("pi-t10", "HIGH")
    assert admin in await routed("pi-t11", "LOW", action_needed=True)

    # Admin turns them off again.
    await _set(client, school["alpha_admin"], notify_low=False, notify_high=False)
    assert admin not in await routed("pi-t12", "HIGH")
    assert admin not in await routed("pi-t13", "LOW")

    # needs_review never pushes, even with everything on.
    await _set(client, school["alpha_staff"], notify_medium=True)
    assert await routed("pi-t14", "HIGH", needs_review=True) == set()


async def test_school_wide_roles_get_other_rooms_but_never_another_school(
    client, unauthenticated_edge_client, school, prevent_external_notifications
):
    await _beta_tokens(school)
    for key in ("alpha_admin", "alpha_counselor", "beta_admin", "beta_counselor"):
        await _set(client, school[key], notify_low=True, notify_medium=True, notify_high=True)
    device = await _device(client, school["alpha_admin"], "pi-b", school["a102"])
    _, pushed = await _pushed(
        unauthenticated_edge_client, device, _payload("pi-b", "LOW"), prevent_external_notifications
    )

    assert {TOKENS["alpha_admin"], TOKENS["alpha_counselor"]} <= pushed
    assert TOKENS["alpha_staff"] not in pushed  # A101's adviser, not A102's
    assert not pushed & {BETA_COUNSELOR_TOKEN, BETA_TEACHER_TOKEN}


async def test_warning_when_everyone_turned_high_off(client, school):
    admin = school["alpha_admin"]
    await _device(client, admin, "pi-warn", school["a101"])

    # Admins never count, even with HIGH on.
    await _set(client, admin, notify_high=True)
    before = await client.get("/classrooms/notification-warnings", headers=auth_headers(admin))
    await _set(client, school["alpha_staff"], notify_high=False)
    adviser_only_off = await client.get(
        "/classrooms/notification-warnings", headers=auth_headers(admin)
    )
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(User)
            .where(User.school_id == school["alpha"], User.role == "counselor")
            .values(notify_high=False)
        )
        await session.commit()
    all_off = await client.get("/classrooms/notification-warnings", headers=auth_headers(admin))

    def silent(response):
        return [w for w in response.json() if w["type"] == "classroom_without_high_notifications"]

    assert silent(before) == []
    assert silent(adviser_only_off) == []  # the counselor still hears threats
    assert [w["message"] for w in silent(all_off)] == [
        "Classroom A101: nobody will be notified of threats"
    ]
