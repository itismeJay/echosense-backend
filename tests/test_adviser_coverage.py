# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""Every room with a device has an adviser, so its alerts always notify someone."""

import logging

from sqlalchemy import delete

from app.database import AsyncSessionLocal
from app.models.classroom_teacher import ClassroomTeacher
from tests.conftest import auth_headers
from tests.test_multi_room_management import _alert_payload, rooms  # noqa: F401
from tests.test_room_alerts import school  # noqa: F401


async def _create_device(client, admin, code, classroom_id):
    return await client.post(
        "/devices",
        json={"device_code": code, "display_name": code, "classroom_id": str(classroom_id)},
        headers=auth_headers(admin),
    )


async def _set_rooms(client, admin, teacher_id, classroom_ids):
    return await client.put(
        f"/users/{teacher_id}/classrooms",
        json={"classroom_ids": [str(item) for item in classroom_ids]},
        headers=auth_headers(admin),
    )


async def test_a_device_cannot_go_into_a_room_without_an_adviser(client, rooms):
    # A102 has no teacher; A101 has alpha_staff.
    refused = await _create_device(client, rooms["alpha_admin"], "pi-noadv", rooms["a102"])
    ok = await _create_device(client, rooms["alpha_admin"], "pi-adv", rooms["a101"])
    move = await client.post(
        f"/devices/{ok.json()['device']['id']}/assign",
        json={"classroom_id": str(rooms["a102"])},
        headers=auth_headers(rooms["alpha_admin"]),
    )

    assert refused.status_code == 409
    assert "Classroom A102 has no adviser" in refused.json()["detail"]
    assert ok.status_code == 201, ok.text
    assert move.status_code == 409


async def test_the_last_adviser_of_a_room_with_a_device_cannot_be_removed(client, school):
    admin = school["alpha_admin"]
    created = await _create_device(client, admin, "pi-last", school["a101"])
    assert created.status_code == 201, created.text

    unassign = await _set_rooms(client, admin, school["alpha_staff"]["id"], [])
    delete_teacher = await client.delete(
        f"/users/{school['alpha_staff']['id']}", headers=auth_headers(admin)
    )
    # A102's only teacher can leave: no device there.
    free = await _set_rooms(client, admin, school["room_b_teacher"]["id"], [])

    assert unassign.status_code == 409
    assert "Classroom A101 has a device" in unassign.json()["detail"]
    assert delete_teacher.status_code == 409
    assert free.status_code == 200

    # With a second adviser the first one can go.
    added = await _set_rooms(client, admin, school["unassigned_teacher"]["id"], [school["a101"]])
    removed = await _set_rooms(client, admin, school["alpha_staff"]["id"], [])
    assert (added.status_code, removed.status_code) == (200, 200)


async def test_admins_see_notification_warnings(client, school):
    admin = school["alpha_admin"]
    created = await _create_device(client, admin, "pi-warn", school["a101"])
    assert created.status_code == 201, created.text
    async with AsyncSessionLocal() as session:  # old data: the adviser link is gone
        await session.execute(
            delete(ClassroomTeacher).where(ClassroomTeacher.classroom_id == school["a101"])
        )
        await session.commit()

    alpha = await client.get("/classrooms/notification-warnings", headers=auth_headers(admin))
    beta = await client.get(
        "/classrooms/notification-warnings", headers=auth_headers(school["beta_admin"])
    )
    cross = await client.get(
        "/classrooms/notification-warnings",
        params={"school_id": str(school["beta"])},
        headers=auth_headers(admin),
    )
    teacher = await client.get(
        "/classrooms/notification-warnings", headers=auth_headers(school["alpha_staff"])
    )

    assert alpha.status_code == 200, alpha.text
    assert [(w["type"], w["message"]) for w in alpha.json()] == [
        (
            "classroom_without_adviser",
            "Classroom A101 has no adviser: alerts won't notify anyone",
        )
    ]
    # Beta has a counselor and its device-free room needs no adviser warning.
    assert beta.json() == []
    assert cross.status_code == 403
    assert teacher.status_code == 403


async def test_a_school_without_a_counselor_is_warned(client, school):
    await client.delete(
        f"/users/{school['alpha_counselor']['id']}", headers=auth_headers(school["alpha_admin"])
    )
    response = await client.get(
        "/classrooms/notification-warnings", headers=auth_headers(school["alpha_admin"])
    )

    assert [w["type"] for w in response.json()] == ["school_without_counselor"]
    assert response.json()[0]["school_name"] == "School Alpha"


async def test_an_alert_nobody_can_receive_is_saved_and_logged(
    client, unauthenticated_edge_client, school, prevent_external_notifications, caplog
):
    created = await _create_device(client, school["alpha_admin"], "pi-none", school["a101"])
    async with AsyncSessionLocal() as session:
        await session.execute(
            delete(ClassroomTeacher).where(ClassroomTeacher.classroom_id == school["a101"])
        )
        await session.commit()
    prevent_external_notifications.reset_mock()

    with caplog.at_level(logging.WARNING, logger="app.routers.alerts"):
        response = await unauthenticated_edge_client.post(
            "/alerts/",
            json=_alert_payload("pi-none", severity="MEDIUM"),
            headers={
                "X-EchoSense-Device-Id": "pi-none",
                "X-EchoSense-Device-Key": created.json()["device_key"],
            },
        )

    assert response.status_code == 200, response.text
    alert_id = response.json()["id"]
    assert f"[PUSH_NO_RECIPIENT] alert_id={alert_id}" in caplog.text
    # The sender gets no tokens and records the push as skipped (no_valid_recipients).
    assert prevent_external_notifications.await_args.args[0] == []
    visible = await client.get(f"/alerts/{alert_id}", headers=auth_headers(school["alpha_admin"]))
    assert visible.status_code == 200
