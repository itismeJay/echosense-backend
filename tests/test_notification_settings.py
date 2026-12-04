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
from tests.test_panel_revisions import _device, _payload, _pushed
from tests.test_room_alerts import TOKENS, school  # noqa: F401

PATH = "/me/notification-settings"
DEFAULTS = {"notify_low": False, "notify_medium": True, "notify_high": True}


async def _set(client, identity, **values):
    response = await client.patch(PATH, json=values, headers=auth_headers(identity))
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("who", ["alpha_admin", "alpha_counselor", "alpha_staff"])
async def test_defaults_for_every_role(client, school, who):
    response = await client.get(PATH, headers=auth_headers(school[who]))

    assert response.status_code == 200, response.text
    assert response.json() == DEFAULTS


async def test_patch_changes_only_own_settings_and_is_audited(client, school):
    updated = await _set(client, school["alpha_staff"], notify_low=True, notify_high=False)
    other = await client.get(PATH, headers=auth_headers(school["alpha_counselor"]))
    again = await client.get(PATH, headers=auth_headers(school["alpha_staff"]))

    assert updated == {"notify_low": True, "notify_medium": True, "notify_high": False}
    assert again.json() == updated
    assert other.json() == DEFAULTS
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
    assert counselor.json() == DEFAULTS


async def _routed(client, edge, school, push, code, severity, **extra):
    device = await _device(client, school["alpha_admin"], code, school["a101"])
    _, pushed = await _pushed(edge, device, _payload(code, severity, **extra), push)
    return pushed or set()


async def test_each_toggle_changes_who_is_pushed(
    client, unauthenticated_edge_client, school, prevent_external_notifications
):
    edge, push = unauthenticated_edge_client, prevent_external_notifications
    adviser, counselor = TOKENS["alpha_staff"], TOKENS["alpha_counselor"]

    # Defaults: LOW nobody, MEDIUM adviser, HIGH adviser + counselor.
    assert await _routed(client, edge, school, push, "pi-t1", "LOW") == set()
    assert await _routed(client, edge, school, push, "pi-t2", "MEDIUM") == {adviser}
    assert await _routed(client, edge, school, push, "pi-t3", "HIGH") == {adviser, counselor}

    # notify_low on: the adviser gets LOW (B1: LOW goes to the room's adviser only).
    await _set(client, school["alpha_staff"], notify_low=True)
    await _set(client, school["alpha_counselor"], notify_low=True)
    assert await _routed(client, edge, school, push, "pi-t4", "LOW") == {adviser}

    # notify_medium off: the adviser no longer gets MEDIUM.
    await _set(client, school["alpha_staff"], notify_medium=False)
    assert await _routed(client, edge, school, push, "pi-t5", "MEDIUM") == set()

    # notify_high off for the counselor: HIGH and action_needed reach only the adviser.
    await _set(client, school["alpha_counselor"], notify_high=False)
    assert await _routed(client, edge, school, push, "pi-t6", "HIGH") == {adviser}
    assert await _routed(client, edge, school, push, "pi-t7", "MEDIUM", action_needed=True) == {
        adviser
    }

    # Turned back on: pushed again.
    await _set(client, school["alpha_counselor"], notify_high=True)
    assert await _routed(client, edge, school, push, "pi-t8", "HIGH") == {adviser, counselor}

    # needs_review never pushes, even with everything on.
    await _set(client, school["alpha_staff"], notify_medium=True)
    assert await _routed(client, edge, school, push, "pi-t9", "HIGH", needs_review=True) == set()


async def test_admins_are_never_pushed_even_with_everything_on(
    client, unauthenticated_edge_client, school, prevent_external_notifications
):
    await _set(client, school["alpha_admin"], notify_low=True)
    for level in ("LOW", "MEDIUM", "HIGH"):
        pushed = await _routed(
            client,
            unauthenticated_edge_client,
            school,
            prevent_external_notifications,
            f"pi-adm-{level.lower()}",
            level,
        )
        assert TOKENS["alpha_admin"] not in pushed


async def test_warning_when_everyone_turned_high_off(client, school):
    admin = school["alpha_admin"]
    await _device(client, admin, "pi-warn", school["a101"])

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
