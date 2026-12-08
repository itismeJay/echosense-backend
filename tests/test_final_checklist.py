"""Final checklist: in-app notifications (REST + SSE), reminders, and the email flows."""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.models.alert import Alert
from app.models.classroom import Classroom
from app.models.audit_log import AuditLog
from app.models.notification import Notification
from app.models.user import User
from app.models.user_token import UserToken
from app.routers import notifications as notifications_router
from app.routers.auth import create_token, pwd_context
from app.services.account_tokens import generate_strong_temporary_password, hash_token
from app.services.alert_reminders import send_unacknowledged_reminders
from app.services.email import send_email as REAL_SEND_EMAIL
from app.services.notification_service import alert_recipient_ids, hub, notify
from tests.conftest import auth_headers, finalized_alert_fields

NEW_EMAIL = "new.teacher@school.test"


def _alert(severity: str, **extra) -> dict:
    payload = finalized_alert_fields()
    payload.update(
        {
            "severity": severity,
            "confidence": 0.82,
            "duration": 1.1,
            "location": "Synthetic Test Classroom",
            "transcribed_text": "synthetic",
            "language": "en",
            "yamnet_ran": False,
            "yamnet_class": "NotRun",
            "yamnet_score": 0.0,
        }
    )
    payload.update(extra)
    return payload


async def _post_alert(client, severity: str, **extra) -> int:
    response = await client.post("/alerts/", json=_alert(severity, **extra))
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _rows(user_id: int) -> list[Notification]:
    async with AsyncSessionLocal() as session:
        return list(
            (
                await session.execute(
                    select(Notification)
                    .where(Notification.user_id == user_id)
                    .order_by(Notification.id)
                )
            )
            .scalars()
            .all()
        )


def _token_from(outbox_item) -> str:
    match = re.search(r"token=([A-Za-z0-9_\-]+)", outbox_item["message"].text)
    assert match, "no token link in email"
    return match.group(1)


def _temp_password_from(outbox_item) -> str:
    match = re.search(r"temporary password: (\S+)", outbox_item["message"].text)
    assert match
    return match.group(1)


async def _actions() -> list[str]:
    async with AsyncSessionLocal() as session:
        return list((await session.execute(select(AuditLog.action_done))).scalars().all())


# ── A: notifications ────────────────────────────────────────────────────────────


async def test_medium_alert_notifies_only_the_adviser(client, identities):
    alert_id = await _post_alert(client, "medium")
    staff_rows = await _rows(identities["staff"]["id"])
    assert [(row.type, row.alert_id) for row in staff_rows] == [("alert_new", alert_id)]
    assert staff_rows[0].link == f"/alerts/{alert_id}"
    assert await _rows(identities["counselor"]["id"]) == []
    assert await _rows(identities["admin"]["id"]) == []


async def test_high_alert_notifies_adviser_and_counselor(client, identities):
    await _post_alert(client, "high")
    assert len(await _rows(identities["staff"]["id"])) == 1
    assert len(await _rows(identities["counselor"]["id"])) == 1
    assert await _rows(identities["admin"]["id"]) == []


async def test_low_alert_notifies_nobody(client, identities):
    await _post_alert(client, "low")
    for role in ("staff", "counselor", "admin"):
        assert await _rows(identities[role]["id"]) == []


async def test_needs_review_never_notifies(identities):
    async with AsyncSessionLocal() as session:
        assert (
            await alert_recipient_ids(
                session,
                school_id=identities["staff"]["school_id"],
                classroom_id=None,
                severity="HIGH",
                action_needed=True,
                needs_review=True,
            )
            == []
        )


async def test_in_app_rows_ignore_phone_push_switches(client, identities):
    async with AsyncSessionLocal() as session:
        await session.execute(update(User).values(notify_medium=False, notify_high=False))
        await session.commit()
    await _post_alert(client, "medium")
    assert len(await _rows(identities["staff"]["id"])) == 1


async def test_list_count_read_and_read_all(client, identities):
    staff = identities["staff"]
    await notify([staff["id"]], "test", "One")
    await notify([staff["id"]], "test", "Two")
    listed = await client.get("/notifications", headers=auth_headers(staff))
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 2 and body["unread_count"] == 2
    assert [item["title"] for item in body["items"]] == ["Two", "One"]
    first_id = body["items"][0]["id"]

    marked = await client.patch(
        f"/notifications/{first_id}", json={"is_read": True}, headers=auth_headers(staff)
    )
    assert marked.status_code == 200 and marked.json()["is_read"] is True
    assert marked.json()["read_at"] is not None
    count = await client.get("/notifications/unread-count", headers=auth_headers(staff))
    assert count.json() == {"count": 1}
    unread = await client.get(
        "/notifications?unread_only=true&limit=1&offset=0", headers=auth_headers(staff)
    )
    assert unread.json()["total"] == 1 and len(unread.json()["items"]) == 1

    unmarked = await client.patch(
        f"/notifications/{first_id}", json={"is_read": False}, headers=auth_headers(staff)
    )
    assert unmarked.json()["is_read"] is False and unmarked.json()["read_at"] is None
    read_all = await client.post("/notifications/read-all", headers=auth_headers(staff))
    assert read_all.json() == {"updated": 2}
    count = await client.get("/notifications/unread-count", headers=auth_headers(staff))
    assert count.json() == {"count": 0}


async def test_nobody_reads_or_changes_someone_elses_notification(client, identities):
    [row_id] = await notify([identities["staff"]["id"]], "test", "Private")
    other = identities["counselor"]
    patched = await client.patch(
        f"/notifications/{row_id}", json={"is_read": True}, headers=auth_headers(other)
    )
    assert patched.status_code == 404
    listed = await client.get("/notifications", headers=auth_headers(other))
    assert listed.json()["items"] == []
    read_all = await client.post("/notifications/read-all", headers=auth_headers(other))
    assert read_all.json() == {"updated": 0}
    assert (await _rows(identities["staff"]["id"]))[0].is_read is False


async def test_notifications_require_a_token(client):
    assert (await client.get("/notifications")).status_code == 401
    assert (await client.get("/notifications/stream")).status_code == 401


async def _next_chunk(iterator) -> str:
    chunk = await asyncio.wait_for(iterator.__anext__(), 2)
    return chunk if isinstance(chunk, str) else chunk.decode()


async def test_stream_delivers_live_events_to_every_tab_and_cleans_up(identities, monkeypatch):
    staff = identities["staff"]
    header = f"Bearer {staff['token']}"
    tab_one = (await notifications_router.notification_stream(header)).body_iterator
    tab_two = (await notifications_router.notification_stream(header)).body_iterator
    assert 'event: unread_count\ndata: {"count":0}' in await _next_chunk(tab_one)
    assert "unread_count" in await _next_chunk(tab_two)
    assert hub.stream_count(staff["id"]) == 2

    await notify([staff["id"]], "test", "Live", link="/alerts")
    for tab in (tab_one, tab_two):
        event = await _next_chunk(tab)
        assert event.startswith("event: notification\n") and '"title":"Live"' in event
        assert '"count":1' in await _next_chunk(tab)

    monkeypatch.setattr(notifications_router, "HEARTBEAT_SECONDS", 0.05)
    assert await _next_chunk(tab_one) == ": heartbeat\n\n"

    await tab_one.aclose()
    await tab_two.aclose()
    assert hub.stream_count(staff["id"]) == 0


async def test_marking_read_pushes_the_new_unread_count(client, identities):
    staff = identities["staff"]
    [row_id] = await notify([staff["id"]], "test", "Badge")
    stream = (
        await notifications_router.notification_stream(f"Bearer {staff['token']}")
    ).body_iterator
    assert '"count":1' in await _next_chunk(stream)
    await client.patch(
        f"/notifications/{row_id}", json={"is_read": True}, headers=auth_headers(staff)
    )
    assert 'event: unread_count\ndata: {"count":0}' in await _next_chunk(stream)
    await stream.aclose()


async def test_review_notifies_the_other_recipients(client, identities):
    alert_id = await _post_alert(client, "high")
    reviewed = await client.post(
        f"/alerts/{alert_id}/review",
        json={"status": "resolved", "outcome": "false_alert"},
        headers=auth_headers(identities["counselor"]),
    )
    assert reviewed.status_code == 200, reviewed.text
    staff_types = [row.type for row in await _rows(identities["staff"]["id"])]
    assert staff_types == ["alert_new", "alert_reviewed"]
    counselor_types = [row.type for row in await _rows(identities["counselor"]["id"])]
    assert counselor_types == ["alert_new"]


async def test_user_created_notifies_admins_not_the_actor(client, org_identities):
    response = await client.post(
        "/users/",
        json={"email": NEW_EMAIL, "role": "staff"},
        headers=auth_headers(org_identities["admin_a"]),
    )
    assert response.status_code == 201, response.text
    assert [row.type for row in await _rows(org_identities["super"]["id"])] == ["user_created"]
    assert await _rows(org_identities["admin_a"]["id"]) == []
    assert await _rows(org_identities["admin_b"]["id"]) == []


async def test_classroom_assignment_notifies_the_teacher(client, identities):
    async with AsyncSessionLocal() as session:
        rooms = [
            str(room_id)
            for room_id in (await session.execute(select(Classroom.id))).scalars().all()
        ]
        extra = Classroom(school_id=identities["staff"]["school_id"], name="Second Room")
        session.add(extra)
        await session.commit()
        rooms.append(str(extra.id))
    response = await client.put(
        f"/users/{identities['staff']['id']}/classrooms",
        json={"classroom_ids": rooms},
        headers=auth_headers(identities["admin"]),
    )
    assert response.status_code == 200, response.text
    assert [row.type for row in await _rows(identities["staff"]["id"])] == ["classrooms_changed"]


async def test_admin_password_reset_notifies_the_user(client, identities):
    response = await client.post(
        f"/users/{identities['staff']['id']}/reset-password",
        headers=auth_headers(identities["admin"]),
    )
    assert response.status_code == 200
    assert [row.type for row in await _rows(identities["staff"]["id"])] == ["password_reset"]


# ── A5: reminder job ────────────────────────────────────────────────────────────


async def _age_alert(alert_id: int, minutes: int) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(Alert)
            .where(Alert.id == alert_id)
            .values(created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes))
        )
        await session.commit()


async def test_reminder_fires_once_for_overdue_unacknowledged_high_alerts(client, identities):
    overdue = await _post_alert(client, "high")
    fresh = await _post_alert(client, "high")
    medium = await _post_alert(client, "medium")
    handled = await _post_alert(client, "high")
    ancient = await _post_alert(client, "high")
    for alert_id in (overdue, medium, handled):
        await _age_alert(alert_id, 31)
    await _age_alert(ancient, 25 * 60)
    await client.post(
        f"/alerts/{handled}/review",
        json={"status": "reviewed"},
        headers=auth_headers(identities["counselor"]),
    )

    assert await send_unacknowledged_reminders(30) == [overdue]
    assert await send_unacknowledged_reminders(30) == []
    assert await send_unacknowledged_reminders(0) == [fresh]
    for role in ("staff", "counselor"):
        reminders = [
            row.alert_id
            for row in await _rows(identities[role]["id"])
            if row.type == "alert_reminder"
        ]
        assert reminders == [overdue, fresh]


# ── B: email flows ──────────────────────────────────────────────────────────────


async def _create(client, identities, sent_emails, **extra) -> dict:
    response = await client.post(
        "/users/",
        json={
            "email": NEW_EMAIL,
            "role": "staff",
            "password": "ignored-pass1",
            "school_id": str(identities["admin"]["school_id"]),
            **extra,
        },
        headers=auth_headers(identities["admin"]),
    )
    assert response.status_code == 201, response.text
    assert response.json()["welcome_email_status"] == "sent"
    assert "temporary_password" not in response.json()
    welcome = sent_emails[-1]
    assert welcome["template"] == "welcome_activation" and welcome["to"] == NEW_EMAIL
    return {
        "id": int(response.json()["id"]),
        "token": _token_from(welcome),
        "temp": _temp_password_from(welcome),
    }


async def _login(client, password, email=NEW_EMAIL):
    return await client.post("/auth/login", json={"email": email, "password": password})


def test_generated_temporary_password_is_strong():
    for _ in range(200):
        value = generate_strong_temporary_password()
        assert len(value) >= 12
        assert any(c.isupper() for c in value) and any(c.islower() for c in value)
        assert any(c.isdigit() for c in value) and any(not c.isalnum() for c in value)


async def test_full_activation_and_forced_change_flow(client, identities, sent_emails):
    created = await _create(client, identities, sent_emails)
    async with AsyncSessionLocal() as session:
        user = await session.get(User, created["id"])
        assert user.must_change_password and not user.email_verified
        expires_in = user.temp_password_expires_at - datetime.now(timezone.utc)
        assert timedelta(hours=71) < expires_in <= timedelta(hours=72)
        assert not pwd_context.verify("ignored-pass1", user.hashed_password)
        assert pwd_context.verify(created["temp"], user.hashed_password)
        stored = (await session.execute(select(UserToken))).scalars().all()
        assert [row.token_hash for row in stored] == [hash_token(created["token"])]
        assert created["token"] not in {row.token_hash for row in stored}

    refused = await _login(client, created["temp"])
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "EMAIL_NOT_VERIFIED"

    verified = await client.post("/auth/verify-email", json={"token": created["token"]})
    assert verified.status_code == 200
    again = await client.post("/auth/verify-email", json={"token": created["token"]})
    assert again.status_code == 400 and again.json()["detail"]["code"] == "TOKEN_USED"

    login = await _login(client, created["temp"])
    assert login.status_code == 200 and login.json()["must_change_password"] is True
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    blocked = await client.get("/alerts/", headers=headers)
    assert blocked.status_code == 403 and blocked.json()["detail"] == "password_change_required"
    assert (await client.get("/auth/me", headers=headers)).status_code == 200
    assert (await client.get("/notifications", headers=headers)).status_code == 200

    changed = await client.post(
        "/auth/change-password",
        json={"current_password": created["temp"], "new_password": "my-own-pass9"},
        headers=headers,
    )
    assert changed.status_code == 200 and changed.json()["must_change_password"] is False
    assert sent_emails[-1]["template"] == "password_changed"
    assert (await client.get("/alerts/", headers=headers)).status_code == 200
    assert (await _login(client, created["temp"])).status_code == 401
    assert (await _login(client, "my-own-pass9")).status_code == 200
    async with AsyncSessionLocal() as session:
        assert (await session.get(User, created["id"])).temp_password_expires_at is None
    assert [row.type for row in await _rows(created["id"])] == ["password_changed"]

    actions = await _actions()
    for action in ("CREATE_USER", "TEMP_PASSWORD_ISSUED", "EMAIL_VERIFIED", "CHANGE_PASSWORD"):
        assert action in actions


async def test_verify_email_bad_and_expired_tokens(client, identities, sent_emails):
    created = await _create(client, identities, sent_emails)
    bad = await client.post("/auth/verify-email", json={"token": "not-a-real-token"})
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "TOKEN_INVALID"
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(UserToken).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await session.commit()
    expired = await client.post("/auth/verify-email", json={"token": created["token"]})
    assert expired.status_code == 400 and expired.json()["detail"]["code"] == "TOKEN_EXPIRED"


async def test_expired_temporary_password_is_refused(client, identities, sent_emails):
    created = await _create(client, identities, sent_emails)
    await client.post("/auth/verify-email", json={"token": created["token"]})
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(User)
            .where(User.id == created["id"])
            .values(temp_password_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
        )
        await session.commit()
    refused = await _login(client, created["temp"])
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "TEMP_PASSWORD_EXPIRED"


async def test_resend_welcome_replaces_password_and_link(client, identities, sent_emails):
    created = await _create(client, identities, sent_emails)
    denied = await client.post(
        f"/admin/users/{created['id']}/resend-welcome", headers=auth_headers(identities["staff"])
    )
    assert denied.status_code == 403
    resent = await client.post(
        f"/admin/users/{created['id']}/resend-welcome", headers=auth_headers(identities["admin"])
    )
    assert resent.status_code == 200, resent.text
    assert resent.json()["welcome_email_status"] == "sent"
    new_token = _token_from(sent_emails[-1])
    new_temp = _temp_password_from(sent_emails[-1])
    old = await client.post("/auth/verify-email", json={"token": created["token"]})
    assert old.json()["detail"]["code"] == "TOKEN_INVALID"
    assert (await client.post("/auth/verify-email", json={"token": new_token})).status_code == 200
    assert (await _login(client, created["temp"])).status_code == 401
    assert (await _login(client, new_temp)).status_code == 200
    assert "WELCOME_EMAIL_RESENT" in await _actions()


async def test_resend_welcome_is_school_scoped(client, org_identities):
    created = await client.post(
        "/users/",
        json={"email": NEW_EMAIL, "role": "staff"},
        headers=auth_headers(org_identities["admin_a"]),
    )
    response = await client.post(
        f"/admin/users/{created.json()['id']}/resend-welcome",
        headers=auth_headers(org_identities["admin_b"]),
    )
    assert response.status_code == 403


async def test_resend_welcome_refuses_active_accounts(client, identities):
    response = await client.post(
        f"/admin/users/{identities['staff']['id']}/resend-welcome",
        headers=auth_headers(identities["admin"]),
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "ALREADY_ACTIVE"


async def test_forgot_password_never_reveals_accounts(client, identities, sent_emails):
    unknown = await client.post("/auth/forgot-password", json={"email": "nobody@school.test"})
    known = await client.post("/auth/forgot-password", json={"email": identities["staff"]["email"]})
    junk = await client.post("/auth/forgot-password", json={"email": "not an email"})
    assert unknown.status_code == known.status_code == junk.status_code == 200
    assert unknown.json() == known.json() == junk.json()
    assert [item["to"] for item in sent_emails] == [identities["staff"]["email"]]
    assert "FORGOT_PASSWORD_REQUESTED" in await _actions()


async def test_forgot_password_rate_limit_and_old_links(client, identities, sent_emails):
    email = identities["staff"]["email"]
    for _ in range(4):
        response = await client.post("/auth/forgot-password", json={"email": email})
        assert response.status_code == 200
    assert len(sent_emails) == 3
    first, last = _token_from(sent_emails[0]), _token_from(sent_emails[-1])
    stale = await client.post(
        "/auth/reset-password", json={"token": first, "new_password": "brand-new-pass1"}
    )
    assert stale.status_code == 400 and stale.json()["detail"]["code"] == "TOKEN_INVALID"
    ok = await client.post(
        "/auth/reset-password", json={"token": last, "new_password": "brand-new-pass1"}
    )
    assert ok.status_code == 200


async def test_reset_password_flow(client, identities, sent_emails):
    staff = identities["staff"]
    old_session = auth_headers(staff)
    await client.post("/auth/forgot-password", json={"email": staff["email"]})
    token = _token_from(sent_emails[-1])
    assert sent_emails[-1]["template"] == "password_reset"

    for weak in ("short1", "lettersonly", "12345678"):
        response = await client.post(
            "/auth/reset-password", json={"token": token, "new_password": weak}
        )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "WEAK_PASSWORD"

    # Sessions started before the reset end (tokens carry whole-second iat).
    await asyncio.sleep(1.05)
    ok = await client.post(
        "/auth/reset-password", json={"token": token, "new_password": "brand-new-pass1"}
    )
    assert ok.status_code == 200
    assert sent_emails[-1]["template"] == "password_changed"
    assert [row.type for row in await _rows(staff["id"])] == ["password_changed"]
    used = await client.post(
        "/auth/reset-password", json={"token": token, "new_password": "another-pass2"}
    )
    assert used.status_code == 400 and used.json()["detail"]["code"] == "TOKEN_USED"
    assert (await client.get("/auth/me", headers=old_session)).status_code == 401
    assert (await _login(client, staff["password"], staff["email"])).status_code == 401
    fresh = await _login(client, "brand-new-pass1", staff["email"])
    assert fresh.status_code == 200
    new_headers = {"Authorization": f"Bearer {fresh.json()['access_token']}"}
    assert (await client.get("/auth/me", headers=new_headers)).status_code == 200
    assert "PASSWORD_RESET" in await _actions()


async def test_reset_password_expired_and_invalid(client, identities, sent_emails):
    await client.post("/auth/forgot-password", json={"email": identities["staff"]["email"]})
    token = _token_from(sent_emails[-1])
    invalid = await client.post(
        "/auth/reset-password", json={"token": "nope", "new_password": "brand-new-pass1"}
    )
    assert invalid.json()["detail"]["code"] == "TOKEN_INVALID"
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(UserToken).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await session.commit()
    expired = await client.post(
        "/auth/reset-password", json={"token": token, "new_password": "brand-new-pass1"}
    )
    assert expired.status_code == 400 and expired.json()["detail"]["code"] == "TOKEN_EXPIRED"


async def test_tokens_and_passwords_never_reach_logs_or_audit(
    client, identities, sent_emails, caplog
):
    caplog.set_level(logging.DEBUG)
    created = await _create(client, identities, sent_emails)
    await client.post("/auth/verify-email", json={"token": created["token"]})
    await client.post("/auth/forgot-password", json={"email": NEW_EMAIL})
    reset_token = _token_from(sent_emails[-1])
    async with AsyncSessionLocal() as session:
        audit = (await session.execute(select(AuditLog))).scalars().all()
    haystack = caplog.text + " ".join(
        f"{row.details} {row.extra_details} {row.affected_item_name}" for row in audit
    )
    for secret in (created["token"], created["temp"], reset_token):
        assert secret not in haystack


async def test_existing_users_stay_verified_and_can_log_in(client, identities):
    response = await _login(client, identities["staff"]["password"], identities["staff"]["email"])
    assert response.status_code == 200


async def test_email_templates_render_branded_html_and_text():
    from app.services import email

    message = email.welcome_activation("ana.cruz@school.test", "Ab3!xyz", "tok123", "DNSC")
    assert "EchoSense &middot; DNSC" in message.html and "Hi Ana Cruz" in message.html
    assert "/email-logo.png" in message.html and "#3ecf8e" in message.html
    assert "/activate?token=tok123" in message.html and "24 hours" in message.text
    assert "wasn't you" in message.text
    reset = email.password_reset("ana@school.test", "tok456")
    assert "/reset-password?token=tok456" in reset.text and "30 minutes" in reset.html
    changed = email.password_changed("ana@school.test", datetime.now(timezone.utc))
    assert "PHT" in changed.text


async def test_email_is_skipped_without_an_api_key(monkeypatch, caplog):
    from app.config import settings
    from app.services import email

    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    caplog.set_level(logging.INFO)
    # The real sender, imported before the autouse fixture replaced it.
    result = await REAL_SEND_EMAIL(
        "x@school.test", email.password_reset("x@school.test", "tok"), template="password_reset"
    )
    assert result.status == "skipped"
    assert "email skipped" in caplog.text and "tok" not in caplog.text


async def test_tokens_issued_before_iat_existed_are_still_valid_until_a_reset(client, identities):
    # create_token now adds iat; sessions with no reset recorded keep working.
    async with AsyncSessionLocal() as session:
        user = await session.get(User, identities["counselor"]["id"])
        token = create_token(user)
    me = await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200


@pytest.mark.parametrize("path", ["/notifications", "/notifications/unread-count"])
async def test_notification_routes_work_during_forced_change(client, identities, path):
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(User)
            .where(User.id == identities["staff"]["id"])
            .values(must_change_password=True)
        )
        await session.commit()
    response = await client.get(path, headers=auth_headers(identities["staff"]))
    assert response.status_code == 200


# ── Follow-up: email_verified on users, severity on notifications ───────────────


async def test_user_responses_include_email_verified(client, identities, sent_emails):
    admin = identities["admin"]
    me = await client.get("/auth/me", headers=auth_headers(admin))
    assert me.json()["email_verified"] is True
    created = await _create(client, identities, sent_emails)
    listed = await client.get("/users/", headers=auth_headers(admin))
    by_id = {int(user["id"]): user for user in listed.json()}
    assert by_id[created["id"]]["email_verified"] is False
    assert by_id[admin["id"]]["email_verified"] is True
    reset = await client.post(f"/users/{created['id']}/reset-password", headers=auth_headers(admin))
    assert reset.status_code == 200, reset.text
    assert reset.json()["user"]["email_verified"] is False
    assigned = await client.put(
        f"/users/{created['id']}/classrooms",
        json={"classroom_ids": []},
        headers=auth_headers(admin),
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["email_verified"] is False


async def test_new_user_response_reports_unverified(client, identities, sent_emails):
    response = await client.post(
        "/users/",
        json={
            "email": "second.new@school.test",
            "role": "staff",
            "school_id": str(identities["admin"]["school_id"]),
        },
        headers=auth_headers(identities["admin"]),
    )
    assert response.status_code == 201, response.text
    assert response.json()["email_verified"] is False


@pytest.mark.parametrize(
    ("posted", "expected"), [("medium", ("medium", False)), ("high", ("high", False))]
)
async def test_alert_notifications_carry_severity(client, identities, posted, expected):
    staff = identities["staff"]
    alert_id = await _post_alert(client, posted)
    rows = await _rows(staff["id"])
    assert [(row.severity, row.action_needed) for row in rows] == [expected]
    listed = await client.get("/notifications", headers=auth_headers(staff))
    item = listed.json()["items"][0]
    assert item["alert_id"] == alert_id
    assert (item["severity"], item["action_needed"]) == expected


async def test_notification_severity_reflects_action_needed(client, identities):
    staff = identities["staff"]
    alert_id = await _post_alert(client, "medium")
    async with AsyncSessionLocal() as session:
        await session.execute(update(Alert).where(Alert.id == alert_id).values(action_needed=True))
        await session.execute(Notification.__table__.delete())
        await session.commit()
    await notify([staff["id"]], "alert_new", "Alert", alert_id=alert_id)
    (row,) = await _rows(staff["id"])
    assert (row.severity, row.action_needed) == ("medium", True)


async def test_non_alert_notifications_have_null_severity(client, identities):
    staff = identities["staff"]
    await notify([staff["id"]], "test", "Plain")
    item = (await client.get("/notifications", headers=auth_headers(staff))).json()["items"][0]
    assert item["severity"] is None and item["action_needed"] is None


async def test_stream_notification_event_carries_severity(client, identities):
    staff = identities["staff"]
    tab = (await notifications_router.notification_stream(f"Bearer {staff['token']}")).body_iterator
    assert "unread_count" in await _next_chunk(tab)
    await _post_alert(client, "high")
    event = await _next_chunk(tab)
    assert event.startswith("event: notification\n")
    assert '"severity":"high"' in event and '"action_needed":false' in event
    await tab.aclose()
