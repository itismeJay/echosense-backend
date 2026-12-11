import os
from unittest.mock import AsyncMock
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from dotenv import dotenv_values
from sqlalchemy import select, text

TEST_DATABASE_URL = os.environ.get("ECHOSENSE_TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    raise RuntimeError(
        "ECHOSENSE_TEST_DATABASE_URL is required; tests refuse to inherit the application database"
    )

parsed_database_url = urlparse(TEST_DATABASE_URL)
if parsed_database_url.scheme not in {
    "postgresql",
    "postgresql+asyncpg",
    "postgresql+psycopg2",
}:
    raise RuntimeError("ECHOSENSE_TEST_DATABASE_URL must select PostgreSQL")
if parsed_database_url.hostname not in {"127.0.0.1", "localhost", "::1"}:
    raise RuntimeError("Audit tests are restricted to a localhost PostgreSQL database")
test_database_name = parsed_database_url.path.lstrip("/").casefold()
if "test" not in test_database_name:
    raise RuntimeError("ECHOSENSE_TEST_DATABASE_URL database name must contain 'test'")
if test_database_name in {"postgres", "production", "prod", "echosense"}:
    raise RuntimeError("ECHOSENSE_TEST_DATABASE_URL names an unsafe application database")
if any(
    marker in test_database_name for marker in ("production", "prod_", "_prod", "live_", "_live")
):
    raise RuntimeError("ECHOSENSE_TEST_DATABASE_URL resembles a production database name")


def _database_identity(database_url: str | None):
    if not database_url:
        return None
    parsed = urlparse(database_url)
    host = parsed.hostname.casefold() if parsed.hostname else None
    if host in {"localhost", "127.0.0.1", "::1"}:
        host = "loopback"
    return (
        host,
        parsed.port or 5432,
        parsed.path.lstrip("/").casefold(),
        parsed.username,
    )


repository_env = dotenv_values(".env")
application_database_url = os.environ.get("DATABASE_URL") or repository_env.get("DATABASE_URL")
if _database_identity(TEST_DATABASE_URL) == _database_identity(application_database_url):
    raise RuntimeError(
        "ECHOSENSE_TEST_DATABASE_URL must not identify the application DATABASE_URL database"
    )

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
# Throwaway Fernet key so Wi-Fi password tests never depend on a developer key.
os.environ["ECHOSENSE_WIFI_SECRET_KEY"] = "hwE6m3xS8N9rK1qV0cJp4tYb2Lz7Ud5Fa6Gi8Ho3Wk0="
os.environ["SECRET_KEY"] = "local-test-secret-not-for-production"
os.environ["RUN_LEGACY_STARTUP_MAINTENANCE"] = "false"
os.environ["SQL_ECHO"] = "false"
os.environ["TRUSTED_PROXY_CIDRS"] = ""
os.environ["TESTING"] = "true"
os.environ["ECHOSENSE_ALLOW_TEST_ALERTS"] = "true"
os.environ["ECHOSENSE_CONTROLLED_TEST_MODE"] = "false"

from app.database import AsyncSessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models.edge_device import EdgeDevice  # noqa: E402
from app.models.classroom import Classroom  # noqa: E402
from app.models.classroom_teacher import ClassroomTeacher  # noqa: E402
from app.models.school import School  # noqa: E402
from app.models.system_settings import SystemSettings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.routers.auth import create_token, pwd_context  # noqa: E402
from app.services import background  # noqa: E402
from app.services.signup_rate_limit import signup_rate_limiter  # noqa: E402
from app.services.device_auth import clear_verified_key_cache  # noqa: E402
from app.services.device_claims import claim_rate_limiter  # noqa: E402
from app.services.login_rate_limit import login_rate_limiter  # noqa: E402

TEST_DEVICE_CODE = "classroom-test-pi"
TEST_DEVICE_KEY = "synthetic-device-key-for-tests-only"
TEST_DEVICE_KEY_HASH = pwd_context.hash(TEST_DEVICE_KEY)


def finalized_alert_fields(event_id=None, *, trigger_type="KEYWORD", test_mode=False) -> dict:
    return {
        "event_id": str(event_id or uuid4()),
        "schema_version": 2,
        "trigger_type": trigger_type,
        "severity_reasons": ["synthetic_test_reason"],
        "review_message": "Unverified possible-aggression alert. Human review required.",
        "device_identifier": TEST_DEVICE_CODE,
        "event_start_timestamp": "2026-08-04T00:00:00Z",
        "event_end_timestamp": "2026-08-04T00:00:01Z",
        "transcription_status": "complete",
        "test_mode": test_mode,
    }


class Phase3TestClient(httpx.AsyncClient):
    drain_background = True

    async def request(self, method, url, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        if method.upper() == "POST" and str(url).split("?", 1)[0].rstrip("/") == "/alerts":
            body = kwargs.get("json")
            if isinstance(body, dict) and body.get("event_id") and "Idempotency-Key" not in headers:
                headers["Idempotency-Key"] = str(body["event_id"])
        response = await super().request(method, url, headers=headers, **kwargs)
        if self.drain_background:
            # Alert delivery runs after the response; existing tests assert its outcome.
            await background.drain()
        return response


@pytest.fixture(autouse=True)
def reset_device_key_cache():
    clear_verified_key_cache()
    yield
    clear_verified_key_cache()


@pytest.fixture(autouse=True)
def prevent_external_notifications(monkeypatch):
    mocked_sender = AsyncMock()
    monkeypatch.setattr("app.routers.alerts.send_expo_pushes", mocked_sender)
    return mocked_sender


@pytest.fixture(autouse=True)
def sent_emails(monkeypatch):
    """Emails are never sent from tests; each call is recorded here instead."""

    from app.services.email import EmailResult

    outbox = []

    async def fake_send(to_email, message, *, template):
        outbox.append({"to": to_email, "template": template, "message": message})
        return EmailResult("sent", 201, f"<test-{len(outbox)}@brevo.test>")

    monkeypatch.setattr("app.services.email.send_email", fake_send)
    return outbox


@pytest.fixture(autouse=True)
def reset_login_rate_limiter():
    login_rate_limiter.reset()
    claim_rate_limiter.reset()
    signup_rate_limiter.reset()
    yield
    login_rate_limiter.reset()
    claim_rate_limiter.reset()
    signup_rate_limiter.reset()


@pytest_asyncio.fixture(autouse=True)
async def isolated_database():
    async with engine.begin() as connection:
        await connection.execute(
            text("ALTER TABLE activity_log DISABLE TRIGGER trg_activity_log_prevent_truncate")
        )
        await connection.execute(
            text(
                """
                TRUNCATE TABLE reports, activity_log, alert_matched_terms, slur_dictionary,
                    system_settings, alerts, edge_devices, users, classrooms, schools
                RESTART IDENTITY CASCADE
                """
            )
        )
        await connection.execute(
            text("ALTER TABLE activity_log ENABLE TRIGGER trg_activity_log_prevent_truncate")
        )

    async with AsyncSessionLocal() as session:
        school = School(name="Synthetic Test School")
        session.add(school)
        await session.flush()
        classroom = Classroom(school_id=school.id, name="Synthetic Test Classroom")
        session.add(classroom)
        await session.flush()
        session.add(
            SystemSettings(
                confidence_threshold=0.55,
                aggression_duration_threshold=2.0,
                device_status="offline",
                stt_model_version="local-test",
                yamnet_version="local-test",
            )
        )
        session.add(
            EdgeDevice(
                device_code=TEST_DEVICE_CODE,
                display_name="Synthetic Test Device",
                school_id=school.id,
                classroom_id=classroom.id,
                legacy_classroom_name=classroom.name,
                legacy_school_name=school.name,
                api_key_hash=TEST_DEVICE_KEY_HASH,
            )
        )
        await session.commit()

    yield


@pytest_asyncio.fixture
async def identities():
    async with AsyncSessionLocal() as session:
        school = await session.scalar(select(School).where(School.name == "Synthetic Test School"))
        users = {
            role: User(
                email=f"{role}@school.test",
                hashed_password=pwd_context.hash(f"{role}-password"),
                role=role,
                school_id=school.id,
                is_super_admin=role == "admin",
            )
            for role in ("admin", "staff", "counselor")
        }
        session.add_all(users.values())
        await session.flush()
        # Teachers see only their rooms' alerts: the school's teacher teaches the test room.
        classroom = await session.scalar(select(Classroom).where(Classroom.school_id == school.id))
        session.add(
            ClassroomTeacher(
                user_id=users["staff"].id, classroom_id=classroom.id, school_id=school.id
            )
        )
        await session.commit()
        for user in users.values():
            await session.refresh(user)

        return {
            role: {
                "id": user.id,
                "email": user.email,
                "password": f"{role}-password",
                "school_id": user.school_id,
                "token": create_token(user),
            }
            for role, user in users.items()
        }


@pytest_asyncio.fixture
async def client():
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with Phase3TestClient(
        transport=transport,
        base_url="http://testserver",
        headers={
            "User-Agent": "EchoSense audit test",
            "X-EchoSense-Device-Id": TEST_DEVICE_CODE,
            "X-EchoSense-Device-Key": TEST_DEVICE_KEY,
        },
    ) as test_client:
        yield test_client


@pytest_asyncio.fixture
async def unauthenticated_edge_client():
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with Phase3TestClient(
        transport=transport,
        base_url="http://testserver",
        headers={"User-Agent": "EchoSense unauthenticated edge test"},
    ) as test_client:
        yield test_client


@pytest_asyncio.fixture
async def edge_device_identity():
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(EdgeDevice).where(EdgeDevice.device_code == TEST_DEVICE_CODE)
        )
        device = result.scalar_one()
        return {
            "id": device.id,
            "device_code": TEST_DEVICE_CODE,
            "device_key": TEST_DEVICE_KEY,
            "headers": {
                "X-EchoSense-Device-Id": TEST_DEVICE_CODE,
                "X-EchoSense-Device-Key": TEST_DEVICE_KEY,
            },
        }


async def activate_account(email: str, password: str) -> None:
    """Stand-in for the emailed activation: verify the email and set a known password."""

    async with AsyncSessionLocal() as session:
        user = await session.scalar(select(User).where(User.email == email))
        user.email_verified = True
        user.hashed_password = pwd_context.hash(password)
        await session.commit()


def auth_headers(identity: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {identity['token']}"}


@pytest_asyncio.fixture
async def org_identities():
    """A school-less super admin plus admin/staff/counselor accounts in schools A and B."""

    async with AsyncSessionLocal() as session:
        school_a = await session.scalar(
            select(School).where(School.name == "Synthetic Test School")
        )
        school_b = School(name="Synthetic Second School")
        session.add(school_b)
        await session.flush()
        specs = {
            "super": ("admin", None, True),
            "admin_a": ("admin", school_a.id, False),
            "staff_a": ("staff", school_a.id, False),
            "counselor_a": ("counselor", school_a.id, False),
            "admin_b": ("admin", school_b.id, False),
            "staff_b": ("staff", school_b.id, False),
        }
        users = {
            key: User(
                email=f"{key}@org.test",
                hashed_password=pwd_context.hash(f"{key}-password"),
                role=role,
                school_id=school_id,
                is_super_admin=is_super_admin,
            )
            for key, (role, school_id, is_super_admin) in specs.items()
        }
        session.add_all(users.values())
        await session.flush()
        # School A's teacher teaches the test room (where the test device is).
        classroom_a = await session.scalar(
            select(Classroom).where(Classroom.school_id == school_a.id)
        )
        session.add(
            ClassroomTeacher(
                user_id=users["staff_a"].id, classroom_id=classroom_a.id, school_id=school_a.id
            )
        )
        await session.commit()
        for user in users.values():
            await session.refresh(user)

        identities = {
            key: {
                "id": user.id,
                "email": user.email,
                "password": f"{key}-password",
                "school_id": user.school_id,
                "token": create_token(user),
            }
            for key, user in users.items()
        }
        identities["school_a_id"] = school_a.id
        identities["school_b_id"] = school_b.id
        return identities
