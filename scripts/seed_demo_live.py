#!/usr/bin/env python3
"""Create or reuse the evaluator demo accounts on the live database (idempotent).

Reads the database URL from ~/echosense-audit/.neon_url and writes the generated
credentials to ~/echosense-audit/test-accounts.local.md (mode 600). Passwords and
the database URL are never printed.

Usage:
    python scripts/seed_demo_live.py --admin A --teacher T --counselor C [--dry-run]
"""

import argparse
import asyncio
import os
import secrets
import string
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

AUDIT_DIR = Path.home() / "echosense-audit"
URL_FILE = AUDIT_DIR / ".neon_url"
ACCOUNTS_FILE = AUDIT_DIR / "test-accounts.local.md"

SCHOOL_NAME = "EchoSense Demo School"
CLASSROOM_NAMES = ("Grade 6 - A", "Grade 6 - B", "Grade 6 - C")
TEACHER_CLASSROOM = "Grade 6 - A"
ROLES = (("admin", "admin"), ("teacher", "staff"), ("counselor", "counselor"))
PASSWORD_ALPHABET = string.ascii_letters + string.digits + "!@#$%^&*-_=+"


def _async_url(raw: str) -> str:
    parts = urlsplit(raw.strip())
    scheme = "postgresql+asyncpg"
    return urlunsplit((scheme, parts.netloc, parts.path, "", ""))


def _strong_password(length: int = 20) -> str:
    while True:
        pw = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))
        if (
            any(c.islower() for c in pw)
            and any(c.isupper() for c in pw)
            and any(c.isdigit() for c in pw)
            and any(c in "!@#$%^&*-_=+" for c in pw)
        ):
            return pw


raw_url = URL_FILE.read_text().strip()
# app.config requires these at import time; the app's own engine is never used here.
os.environ["DATABASE_URL"] = _async_url(raw_url)
os.environ.setdefault("SECRET_KEY", secrets.token_urlsafe(32))

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.main  # noqa: E402,F401  (registers every mapper)
from app.models.classroom import Classroom  # noqa: E402
from app.models.classroom_teacher import ClassroomTeacher  # noqa: E402
from app.models.school import School  # noqa: E402
from app.models.school_settings import SchoolSettings  # noqa: E402
from app.models.user import User  # noqa: E402
from app.routers.auth import pwd_context  # noqa: E402
from app.services.audit import (  # noqa: E402
    AuditAction,
    AuditResource,
    AuditStatus,
    record_audit_event,
)

ACTOR = {"actor_email": "seed_demo_live", "actor_role": "system"}


async def _audit(db, action, resource, resource_id, target, description, school_id, meta=None):
    await record_audit_event(
        db,
        None,
        action,
        resource,
        AuditStatus.SUCCESS,
        resource_id=resource_id,
        target=target,
        description=description,
        metadata=meta,
        school_id=school_id,
        **ACTOR,
    )


async def run(args) -> None:
    engine = create_async_engine(_async_url(raw_url), connect_args={"ssl": "require"})
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    plan: list[str] = []
    credentials: list[tuple[str, str, str]] = []

    async with Session() as db:
        school = (
            await db.execute(
                select(School).where(func.lower(func.btrim(School.name)) == SCHOOL_NAME.lower())
            )
        ).scalar_one_or_none()
        if school is None:
            plan.append(f"school '{SCHOOL_NAME}': create")
            if not args.dry_run:
                school = School(name=SCHOOL_NAME)
                db.add(school)
                await db.flush()
                db.add(SchoolSettings(school_id=school.id))
                await _audit(db, AuditAction.CREATE_SCHOOL, AuditResource.SCHOOL, school.id,
                             SCHOOL_NAME, "Demo seed created the school.", school.id)
        else:
            plan.append(f"school '{SCHOOL_NAME}': reuse")

        rooms: dict[str, Classroom] = {}
        for name in CLASSROOM_NAMES:
            room = None
            if school is not None and school.id is not None:
                room = (
                    await db.execute(
                        select(Classroom).where(
                            Classroom.school_id == school.id,
                            func.lower(func.btrim(Classroom.name)) == name.lower(),
                        )
                    )
                ).scalar_one_or_none()
            if room is None:
                plan.append(f"classroom '{name}': create")
                if not args.dry_run:
                    room = Classroom(school_id=school.id, name=name)
                    db.add(room)
                    await db.flush()
                    await _audit(db, AuditAction.CREATE_CLASSROOM, AuditResource.CLASSROOM,
                                 room.id, name, "Demo seed created the classroom.", school.id)
            else:
                plan.append(f"classroom '{name}': reuse")
            rooms[name] = room

        for label, role in ROLES:
            email = getattr(args, label).strip().lower()
            user = (
                await db.execute(select(User).where(func.lower(User.email) == email))
            ).scalar_one_or_none()
            if user is not None and (user.is_super_admin or user.role != role or (
                school is not None and user.school_id != school.id
            )):
                raise SystemExit(f"{label}: {email} exists with another role/school; aborting")
            action = "reset password" if user is not None else "create"
            plan.append(f"{label} ({role}) {email}: {action}, verified, no forced change")
            if args.dry_run:
                continue
            password = _strong_password()
            if user is None:
                user = User(email=email, role=role, school_id=school.id)
                db.add(user)
            user.hashed_password = pwd_context.hash(password)
            user.email_verified = True
            user.must_change_password = False
            user.temp_password_expires_at = None
            await db.flush()
            if action == "create":
                await _audit(db, AuditAction.CREATE_USER, AuditResource.USER, user.id, email,
                             "Demo seed created a user account.", school.id,
                             {"role": role, "is_super_admin": False})
            credentials.append((label, email, password))

            if role == "staff":
                room = rooms[TEACHER_CLASSROOM]
                link = await db.get(ClassroomTeacher, (user.id, room.id))
                if link is None:
                    db.add(ClassroomTeacher(user_id=user.id, classroom_id=room.id,
                                            school_id=school.id))
                    await _audit(db, AuditAction.ASSIGN_TEACHER_CLASSROOMS, AuditResource.USER,
                                 user.id, email, "Demo seed assigned the teacher's classroom.",
                                 school.id, {"classrooms": [TEACHER_CLASSROOM]})
        if args.dry_run:
            plan.append(f"teacher -> '{TEACHER_CLASSROOM}': assign if missing")
            await db.rollback()
        else:
            await db.commit()
    await engine.dispose()

    print("DRY RUN (nothing written)" if args.dry_run else "Applied")
    for line in plan:
        print(" -", line)
    if credentials:
        lines = ["# EchoSense live test accounts", "", "| role | email | password |",
                 "|---|---|---|"]
        lines += [f"| {r} | {e} | `{p}` |" for r, e, p in credentials]
        fd = os.open(ACCOUNTS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(ACCOUNTS_FILE, 0o600)
        print(f"Credentials written to {ACCOUNTS_FILE} (600, not displayed)")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--admin", required=True)
    p.add_argument("--teacher", required=True)
    p.add_argument("--counselor", required=True)
    p.add_argument("--dry-run", action="store_true")
    asyncio.run(run(p.parse_args()))


if __name__ == "__main__":
    main()
