"""Self-signup with a school join code, email verification and admin approval."""

from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.classroom import Classroom
from app.models.classroom_teacher import ClassroomTeacher
from app.models.notification import Notification
from app.models.school import School
from app.models.user import User
from app.services.signup_rate_limit import signup_rate_limiter
from tests.conftest import auth_headers

PASSWORD = "secret-pass-9"


async def _code(school_id) -> str:
    async with AsyncSessionLocal() as session:
        return (await session.get(School, school_id)).join_code


def _body(code, email="new.teacher@org.test", **extra):
    return {
        "full_name": "  Ana   Reyes ",
        "email": email,
        "password": PASSWORD,
        "school_code": code,
        **extra,
    }


def _token(sent_emails, template="signup_verification") -> str:
    message = [item for item in sent_emails if item["template"] == template][-1]["message"]
    link = next(word for word in message.text.split() if "token=" in word)
    return parse_qs(urlparse(link).query)["token"][0]


async def _user(email) -> User:
    async with AsyncSessionLocal() as session:
        return await session.scalar(select(User).where(User.email == email))


async def _actions(action):
    async with AsyncSessionLocal() as session:
        return (
            (await session.execute(select(AuditLog).where(AuditLog.action_done == action)))
            .scalars()
            .all()
        )


async def _signed_up(
    client, org_identities, sent_emails, *, verify=True, email="new.teacher@org.test"
):
    code = await _code(org_identities["school_a_id"])
    response = await client.post("/auth/signup", json=_body(code.lower(), email=email))
    assert response.status_code == 202, response.text
    if verify:
        verified = await client.post("/auth/verify-email", json={"token": _token(sent_emails)})
        assert verified.status_code == 200, verified.text
    return await _user(email)


@pytest.mark.asyncio
async def test_signup_creates_a_pending_unverified_user_and_emails_a_link(
    client, org_identities, sent_emails
):
    user = await _signed_up(client, org_identities, sent_emails, verify=False)

    assert user.full_name == "Ana Reyes"
    assert user.role == "pending"
    assert user.account_status == "pending_approval"
    assert user.email_verified is False
    assert user.school_id == org_identities["school_a_id"]
    assert not (user.notify_low or user.notify_medium or user.notify_high)
    [email] = [item for item in sent_emails if item["template"] == "signup_verification"]
    assert email["to"] == "new.teacher@org.test"
    assert "Ana Reyes" in email["message"].text
    assert "/verify-email?token=" in email["message"].text
    [log] = await _actions("SIGNUP_REQUESTED")
    assert log.result == "SUCCESS"
    assert log.school_id == user.school_id
    assert PASSWORD not in str(log.extra_details)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["NOPE1234", ""])
async def test_unknown_school_code_is_a_generic_error(client, org_identities, code):
    response = await client.post("/auth/signup", json=_body(code))

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "SIGNUP_INVALID"
    assert await _user("new.teacher@org.test") is None


@pytest.mark.asyncio
async def test_inactive_school_code_is_the_same_generic_error(client, org_identities):
    async with AsyncSessionLocal() as session:
        school = await session.get(School, org_identities["school_b_id"])
        school.is_active = False
        code = school.join_code
        await session.commit()

    response = await client.post("/auth/signup", json=_body(code))

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "SIGNUP_INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["short1", "lettersonly", "12345678901"])
async def test_signup_uses_the_reset_password_rules(client, org_identities, password):
    code = await _code(org_identities["school_a_id"])

    response = await client.post("/auth/signup", json={**_body(code), "password": password})

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "WEAK_PASSWORD"


@pytest.mark.asyncio
async def test_signup_requires_a_name_and_valid_email(client, org_identities):
    code = await _code(org_identities["school_a_id"])

    blank = await client.post("/auth/signup", json={**_body(code), "full_name": "   "})
    bad_email = await client.post("/auth/signup", json=_body(code, email="nope"))
    long_name = await client.post("/auth/signup", json={**_body(code), "full_name": "x" * 121})

    assert {blank.status_code, bad_email.status_code, long_name.status_code} == {422}


@pytest.mark.asyncio
async def test_existing_email_gets_the_same_answer_and_no_account_change(
    client, org_identities, sent_emails
):
    code = await _code(org_identities["school_a_id"])
    staff = org_identities["staff_a"]

    response = await client.post("/auth/signup", json=_body(code, email=staff["email"].upper()))

    assert response.status_code == 202
    assert sent_emails == []
    user = await _user(staff["email"])
    assert user.role == "staff" and user.account_status == "active"
    [log] = await _actions("SIGNUP_REQUESTED")
    assert log.result == "FAILURE"


@pytest.mark.asyncio
async def test_repeating_an_unverified_signup_sends_a_new_link_and_old_one_stops(
    client, org_identities, sent_emails
):
    await _signed_up(client, org_identities, sent_emails, verify=False)
    first = _token(sent_emails)
    await _signed_up(client, org_identities, sent_emails, verify=False)
    second = _token(sent_emails)

    assert first != second
    old = await client.post("/auth/verify-email", json={"token": first})
    new = await client.post("/auth/verify-email", json={"token": second})
    again = await client.post("/auth/verify-email", json={"token": second})
    assert old.status_code == 400
    assert new.status_code == 200
    assert again.json()["detail"]["code"] == "TOKEN_USED"


@pytest.mark.asyncio
async def test_signup_is_rate_limited_per_email_and_per_ip(client, org_identities, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "SIGNUP_MAX_PER_EMAIL", 2)
    monkeypatch.setattr(settings, "SIGNUP_MAX_PER_IP", 4)
    code = await _code(org_identities["school_a_id"])

    statuses = [
        (await client.post("/auth/signup", json=_body(code, email="same@org.test"))).status_code
        for _ in range(3)
    ]
    assert statuses == [202, 202, 429]

    # Wrong codes count too, so codes cannot be guessed; then the IP is blocked.
    guesses = [
        (await client.post("/auth/signup", json=_body("WRONG999", email=f"g{i}@org.test")))
        for i in range(3)
    ]
    assert [item.status_code for item in guesses] == [400, 400, 429]
    assert int(guesses[-1].headers["Retry-After"]) > 0
    signup_rate_limiter.reset()
    assert (
        await client.post("/auth/signup", json=_body(code, email="later@org.test"))
    ).status_code == 202


@pytest.mark.asyncio
async def test_unverified_signup_cannot_sign_in(client, org_identities, sent_emails):
    await _signed_up(client, org_identities, sent_emails, verify=False)

    response = await client.post(
        "/auth/login", json={"email": "new.teacher@org.test", "password": PASSWORD}
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "EMAIL_NOT_VERIFIED"


@pytest.mark.asyncio
async def test_verified_signup_stays_pending_and_admins_are_told(
    client, org_identities, sent_emails
):
    code = await _code(org_identities["school_a_id"])
    await client.post("/auth/signup", json=_body(code))
    verified = await client.post("/auth/verify-email", json={"token": _token(sent_emails)})

    assert "approve" in verified.json()["message"]
    user = await _user("new.teacher@org.test")
    assert user.email_verified is True
    assert user.account_status == "pending_approval"
    assert user.role == "pending"
    async with AsyncSessionLocal() as session:
        notified = set(
            (
                await session.execute(
                    select(Notification.user_id).where(Notification.type == "signup_pending")
                )
            )
            .scalars()
            .all()
        )
    assert org_identities["admin_a"]["id"] in notified
    assert org_identities["super"]["id"] in notified
    assert org_identities["admin_b"]["id"] not in notified
    assert org_identities["staff_a"]["id"] not in notified


@pytest.mark.asyncio
async def test_pending_user_signs_in_to_a_waiting_state_without_data(
    client, org_identities, sent_emails
):
    await _signed_up(client, org_identities, sent_emails)

    login = await client.post(
        "/auth/login", json={"email": "new.teacher@org.test", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    assert login.json()["user"]["account_status"] == "pending_approval"
    assert login.json()["user"]["full_name"] == "Ana Reyes"
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    me = await client.get("/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["account_status"] == "pending_approval"
    for path in ("/alerts/", "/classrooms/", "/me/notification-settings", "/dictionary/"):
        blocked = await client.get(path, headers=headers)
        assert blocked.status_code == 403, path
        assert blocked.json()["detail"] == "approval_pending", path
    users = await client.get("/users/", headers=headers)
    assert users.status_code == 403


@pytest.mark.asyncio
async def test_admin_lists_only_their_schools_pending_users(client, org_identities, sent_emails):
    await _signed_up(client, org_identities, sent_emails, verify=False)

    mine = await client.get("/users/pending", headers=auth_headers(org_identities["admin_a"]))
    other = await client.get("/users/pending", headers=auth_headers(org_identities["admin_b"]))
    staff = await client.get("/users/pending", headers=auth_headers(org_identities["staff_a"]))
    everyone = await client.get("/users/", headers=auth_headers(org_identities["admin_a"]))

    assert [item["email"] for item in mine.json()] == ["new.teacher@org.test"]
    assert mine.json()[0]["email_verified"] is False
    assert other.json() == []
    assert staff.status_code == 403
    assert "new.teacher@org.test" not in [item["email"] for item in everyone.json()]


@pytest.mark.asyncio
async def test_approve_as_teacher_with_classrooms(client, org_identities, sent_emails):
    user = await _signed_up(client, org_identities, sent_emails)
    async with AsyncSessionLocal() as session:
        room = await session.scalar(
            select(Classroom).where(Classroom.school_id == org_identities["school_a_id"])
        )

    response = await client.post(
        f"/users/{user.id}/approve",
        json={"role": "teacher", "classroom_ids": [str(room.id)]},
        headers=auth_headers(org_identities["admin_a"]),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["role"] == "staff"
    assert body["account_status"] == "active"
    assert body["classroom_ids"] == [str(room.id)]
    approved = await _user(user.email)
    assert (approved.notify_low, approved.notify_medium, approved.notify_high) == (
        False,
        True,
        True,
    )
    [email] = [item for item in sent_emails if item["template"] == "account_approved"]
    assert email["to"] == user.email and "a teacher" in email["message"].text
    async with AsyncSessionLocal() as session:
        assert await session.scalar(
            select(Notification.id).where(
                Notification.user_id == user.id, Notification.type == "account_approved"
            )
        )
        assert (
            await session.scalar(
                select(ClassroomTeacher.classroom_id).where(ClassroomTeacher.user_id == user.id)
            )
            == room.id
        )
    [log] = await _actions("APPROVE_USER")
    assert log.school_id == org_identities["school_a_id"]

    login = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    alerts = await client.get(
        "/alerts/", headers={"Authorization": f"Bearer {login.json()['access_token']}"}
    )
    assert alerts.status_code == 200


@pytest.mark.asyncio
async def test_approve_as_counselor(client, org_identities, sent_emails):
    user = await _signed_up(client, org_identities, sent_emails)
    headers = auth_headers(org_identities["admin_a"])

    with_rooms = await client.post(
        f"/users/{user.id}/approve",
        json={"role": "counselor", "classroom_ids": [str(org_identities["school_a_id"])]},
        headers=headers,
    )
    admin_role = await client.post(
        f"/users/{user.id}/approve", json={"role": "admin"}, headers=headers
    )
    response = await client.post(
        f"/users/{user.id}/approve", json={"role": "counselor"}, headers=headers
    )
    again = await client.post(
        f"/users/{user.id}/approve", json={"role": "counselor"}, headers=headers
    )

    assert with_rooms.status_code == 422
    assert admin_role.status_code == 422
    assert response.status_code == 200
    assert response.json()["role"] == "counselor"
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "NOT_PENDING"


@pytest.mark.asyncio
async def test_approval_needs_a_verified_email_and_the_same_school(
    client, org_identities, sent_emails
):
    user = await _signed_up(client, org_identities, sent_emails, verify=False)

    unverified = await client.post(
        f"/users/{user.id}/approve",
        json={"role": "teacher"},
        headers=auth_headers(org_identities["admin_a"]),
    )
    other_school = await client.post(
        f"/users/{user.id}/approve",
        json={"role": "teacher"},
        headers=auth_headers(org_identities["admin_b"]),
    )
    counselor = await client.post(
        f"/users/{user.id}/approve",
        json={"role": "teacher"},
        headers=auth_headers(org_identities["counselor_a"]),
    )

    assert unverified.status_code == 409
    assert unverified.json()["detail"]["code"] == "EMAIL_NOT_VERIFIED"
    assert other_school.status_code == 403
    assert counselor.status_code == 403
    assert (await _user(user.email)).account_status == "pending_approval"


@pytest.mark.asyncio
async def test_approve_with_another_schools_classroom_is_refused(
    client, org_identities, sent_emails
):
    user = await _signed_up(client, org_identities, sent_emails)
    async with AsyncSessionLocal() as session:
        room = Classroom(school_id=org_identities["school_b_id"], name="B room")
        session.add(room)
        await session.commit()
        room_id = room.id

    response = await client.post(
        f"/users/{user.id}/approve",
        json={"role": "teacher", "classroom_ids": [str(room_id)]},
        headers=auth_headers(org_identities["admin_a"]),
    )

    assert response.status_code == 422
    assert (await _user(user.email)).account_status == "pending_approval"


@pytest.mark.asyncio
async def test_reject_blocks_sign_in_and_emails_the_person(client, org_identities, sent_emails):
    user = await _signed_up(client, org_identities, sent_emails)
    login = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    old_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    response = await client.post(
        f"/users/{user.id}/reject",
        json={"reason": "Not  staff here"},
        headers=auth_headers(org_identities["admin_a"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["account_status"] == "rejected"
    [email] = [item for item in sent_emails if item["template"] == "account_rejected"]
    assert "Not staff here" in email["message"].text
    [log] = await _actions("REJECT_USER")
    assert log.school_id == org_identities["school_a_id"]
    refused = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "ACCOUNT_REJECTED"
    assert (await client.get("/auth/me", headers=old_headers)).status_code == 403
    pending = await client.get("/users/pending", headers=auth_headers(org_identities["admin_a"]))
    assert pending.json() == []
    # A rejected email cannot quietly sign up again.
    code = await _code(org_identities["school_a_id"])
    await client.post("/auth/signup", json=_body(code, email=user.email))
    assert (await _user(user.email)).account_status == "rejected"


@pytest.mark.asyncio
async def test_reject_without_a_body_and_not_twice(client, org_identities, sent_emails):
    user = await _signed_up(client, org_identities, sent_emails, verify=False)
    headers = auth_headers(org_identities["admin_a"])

    first = await client.post(f"/users/{user.id}/reject", headers=headers)
    second = await client.post(f"/users/{user.id}/reject", headers=headers)
    other = await client.post(f"/users/{org_identities['staff_a']['id']}/reject", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 409
    assert other.status_code == 409
    # Their pending verification link no longer works.
    assert (
        await client.post("/auth/verify-email", json={"token": _token(sent_emails)})
    ).status_code == 400


@pytest.mark.asyncio
async def test_pending_users_get_no_alert_notifications(client, org_identities, sent_emails):
    from app.services.notification_service import admin_ids_for_school, alert_viewer_ids

    user = await _signed_up(client, org_identities, sent_emails)
    async with AsyncSessionLocal() as session:
        viewers = await alert_viewer_ids(
            session, school_id=org_identities["school_a_id"], classroom_id=None
        )
        admins = await admin_ids_for_school(session, org_identities["school_a_id"])
    assert user.id not in viewers and user.id not in admins
