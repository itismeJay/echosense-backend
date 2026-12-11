"""Signup polish: verify-email status, pending link, names and created_at in responses."""

import pytest
import sqlalchemy as sa
from sqlalchemy import select, update
from sqlalchemy.pool import NullPool

from app.database import AsyncSessionLocal
from app.models.classroom import Classroom
from app.models.notification import Notification
from app.models.user import User
from tests.conftest import auth_headers
from tests.test_self_signup import _body, _code, _signed_up, _token, _user
from tests.test_self_signup_migration import (  # noqa: F401
    _sync_url,
    _upgrade_to,
    disposable_database,  # noqa: F811
    keep_application_logging,
)


async def _name(identity, full_name):
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(User).where(User.id == identity["id"]).values(full_name=full_name)
        )
        await session.commit()


@pytest.mark.asyncio
async def test_verify_email_reports_pending_status_and_links_admins_to_pending_page(
    client, org_identities, sent_emails
):
    code = await _code(org_identities["school_a_id"])
    await client.post("/auth/signup", json=_body(code))
    verified = await client.post("/auth/verify-email", json={"token": _token(sent_emails)})

    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "pending_approval"
    async with AsyncSessionLocal() as session:
        links = set(
            (
                await session.execute(
                    select(Notification.link).where(Notification.type == "signup_pending")
                )
            ).scalars()
        )
    assert links == {"/people/pending"}


@pytest.mark.asyncio
async def test_user_out_has_created_at(client, org_identities, sent_emails):
    user = await _signed_up(client, org_identities, sent_emails)
    pending = await client.get("/users/pending", headers=auth_headers(org_identities["admin_a"]))

    [listed] = [item for item in pending.json() if item["id"] == str(user.id)]
    assert listed["created_at"]
    assert (await _user(user.email)).created_at is not None


@pytest.mark.asyncio
async def test_classroom_teachers_and_audit_actors_carry_full_name(
    client, org_identities, sent_emails
):
    await _name(org_identities["admin_a"], "Admin Alpha")
    user = await _signed_up(client, org_identities, sent_emails)
    async with AsyncSessionLocal() as session:
        room = await session.scalar(
            select(Classroom).where(Classroom.school_id == org_identities["school_a_id"])
        )
    approved = await client.post(
        f"/users/{user.id}/approve",
        json={"role": "teacher", "classroom_ids": [str(room.id)]},
        headers=auth_headers(org_identities["admin_a"]),
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["created_at"]

    headers = auth_headers(org_identities["admin_a"])
    rooms = await client.get("/classrooms", headers=headers)
    [listed] = [item for item in rooms.json() if item["id"] == str(room.id)]
    assert {"id": str(user.id), "email": user.email, "full_name": "Ana Reyes"} in listed["teachers"]

    logs = await client.get("/audit-logs", headers=headers)
    assert logs.status_code == 200, logs.text
    mine = [
        item
        for item in logs.json()["items"]
        if item["done_by_user_id"] == str(org_identities["admin_a"]["id"])
    ]
    assert mine and all(item["done_by_full_name"] == "Admin Alpha" for item in mine)


def test_migration_0033_leaves_existing_users_null_and_dates_new_ones(
    disposable_database,  # noqa: F811
    monkeypatch,
):
    _upgrade_to(disposable_database, "20261211_0032", monkeypatch)
    engine = sa.create_engine(_sync_url(disposable_database), poolclass=NullPool)
    insert = "INSERT INTO users (email, hashed_password, role) VALUES (:e, 'h', 'staff')"
    with engine.begin() as connection:
        connection.execute(sa.text(insert), {"e": "old@x.test"})
    _upgrade_to(disposable_database, "20261211_0033", monkeypatch)
    with engine.begin() as connection:
        connection.execute(sa.text(insert), {"e": "new@x.test"})
        rows = dict(connection.execute(sa.text("SELECT email, created_at FROM users")).all())
    engine.dispose()
    assert rows["old@x.test"] is None
    assert rows["new@x.test"] is not None
