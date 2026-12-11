"""users.full_name on create/edit/responses, and school join codes."""

import pytest
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.school import School
from tests.conftest import auth_headers


@pytest.mark.asyncio
async def test_admin_creates_a_user_with_a_full_name(client, org_identities):
    response = await client.post(
        "/users/",
        json={"email": "maria@org.test", "role": "admin", "full_name": " Maria  Santos "},
        headers=auth_headers(org_identities["admin_a"]),
    )

    assert response.status_code == 201, response.text
    assert response.json()["full_name"] == "Maria Santos"
    assert response.json()["account_status"] == "active"
    listed = await client.get("/users/", headers=auth_headers(org_identities["admin_a"]))
    names = {item["email"]: item["full_name"] for item in listed.json()}
    assert names["maria@org.test"] == "Maria Santos"
    assert names["staff_a@org.test"] is None


@pytest.mark.asyncio
async def test_admin_edits_names_and_it_is_audited(client, org_identities):
    staff = org_identities["staff_a"]
    headers = auth_headers(org_identities["admin_a"])

    renamed = await client.patch(
        f"/users/{staff['id']}", json={"full_name": "Ana Reyes"}, headers=headers
    )
    cleared = await client.patch(f"/users/{staff['id']}", json={"full_name": "  "}, headers=headers)
    own = await client.patch(
        f"/users/{org_identities['admin_a']['id']}", json={"full_name": "Maria"}, headers=headers
    )
    me = await client.get("/auth/me", headers=headers)

    assert renamed.status_code == 200 and renamed.json()["full_name"] == "Ana Reyes"
    assert cleared.json()["full_name"] is None
    assert own.status_code == 200
    assert me.json()["full_name"] == "Maria"
    async with AsyncSessionLocal() as session:
        logs = (
            (await session.execute(select(AuditLog).where(AuditLog.action_done == "UPDATE_USER")))
            .scalars()
            .all()
        )
    assert len(logs) == 3


@pytest.mark.asyncio
async def test_edit_is_school_scoped_and_admin_only(client, org_identities):
    staff_a = org_identities["staff_a"]["id"]

    other_school = await client.patch(
        f"/users/{staff_a}",
        json={"full_name": "X"},
        headers=auth_headers(org_identities["admin_b"]),
    )
    not_admin = await client.patch(
        f"/users/{staff_a}",
        json={"full_name": "X"},
        headers=auth_headers(org_identities["counselor_a"]),
    )
    super_target = await client.patch(
        f"/users/{org_identities['super']['id']}",
        json={"full_name": "X"},
        headers=auth_headers(org_identities["admin_a"]),
    )
    unknown_field = await client.patch(
        f"/users/{staff_a}", json={"role": "admin"}, headers=auth_headers(org_identities["admin_a"])
    )
    too_long = await client.patch(
        f"/users/{staff_a}",
        json={"full_name": "x" * 121},
        headers=auth_headers(org_identities["admin_a"]),
    )

    assert other_school.status_code == 403
    assert not_admin.status_code == 403
    assert super_target.status_code == 403
    assert unknown_field.status_code == 422
    assert too_long.status_code == 422


@pytest.mark.asyncio
async def test_school_admin_reads_and_regenerates_their_join_code(client, org_identities):
    school_id = org_identities["school_a_id"]
    headers = auth_headers(org_identities["admin_a"])

    read = await client.get(f"/schools/{school_id}/join-code", headers=headers)
    regenerated = await client.post(f"/schools/{school_id}/join-code/regenerate", headers=headers)

    assert read.status_code == 200
    old, new = read.json()["join_code"], regenerated.json()["join_code"]
    assert len(old) == 8 and len(new) == 8 and old != new
    async with AsyncSessionLocal() as session:
        assert (await session.get(School, school_id)).join_code == new
        [log] = (
            (
                await session.execute(
                    select(AuditLog).where(AuditLog.action_done == "REGENERATE_JOIN_CODE")
                )
            )
            .scalars()
            .all()
        )
    assert log.school_id == school_id
    assert new not in str(log.extra_details) and new not in (log.details or "")
    stale = await client.post(
        "/auth/signup",
        json={
            "full_name": "A",
            "email": "a@org.test",
            "password": "secret-pass-9",
            "school_code": old,
        },
    )
    assert stale.status_code == 400


@pytest.mark.asyncio
async def test_join_code_access_is_scoped(client, org_identities):
    school_a = org_identities["school_a_id"]

    other = await client.get(
        f"/schools/{school_a}/join-code", headers=auth_headers(org_identities["admin_b"])
    )
    teacher = await client.get(
        f"/schools/{school_a}/join-code", headers=auth_headers(org_identities["staff_a"])
    )
    regenerate_other = await client.post(
        f"/schools/{school_a}/join-code/regenerate",
        headers=auth_headers(org_identities["admin_b"]),
    )
    super_admin = await client.post(
        f"/schools/{school_a}/join-code/regenerate", headers=auth_headers(org_identities["super"])
    )
    listed = await client.get("/schools", headers=auth_headers(org_identities["super"]))

    assert other.status_code == 403
    assert teacher.status_code == 403
    assert regenerate_other.status_code == 403
    assert super_admin.status_code == 200
    assert all(len(item["join_code"]) == 8 for item in listed.json())


@pytest.mark.asyncio
async def test_new_schools_get_unique_join_codes(client, org_identities):
    headers = auth_headers(org_identities["super"])
    created = [
        (await client.post("/schools", json={"name": f"New {i}"}, headers=headers)).json()
        for i in range(3)
    ]
    codes = [item["join_code"] for item in created]
    assert len(set(codes)) == 3
