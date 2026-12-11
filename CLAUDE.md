# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
pip install -r requirements.txt

# Run development server (auto-reload)
uvicorn app.main:app --reload

# Production start (used by Render)
uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

Do not run `seed_users.py` outside a disposable local environment. It requires explicit
operator-provided credentials and makes super-admin access opt-in. Tests use pytest and Ruff is
configured in `pyproject.toml`.

## Environment

Requires a `.env` file at the project root:

```
DATABASE_URL=postgresql+asyncpg://user:password@host/dbname
SECRET_KEY=your-secret-key
RUN_LEGACY_STARTUP_MAINTENANCE=false
```

## Architecture

**Entry point**: `app/main.py` — registers all routers. Alembic is the required
schema-management path; legacy startup maintenance is disabled by default.

**Database** (`app/database.py`): Async SQLAlchemy with asyncpg. The `DATABASE_URL` from settings is rewritten at import time to swap `postgresql://` → `postgresql+asyncpg://` and strip SSL params. Use `get_db()` as a FastAPI dependency to get an `AsyncSession`.

**Config** (`app/config.py`): pydantic-settings `Settings` class. `DATABASE_URL`
and `SECRET_KEY` are required and have no production fallback.

**Layer pattern**: models (`app/models/`) define SQLAlchemy ORM tables, schemas (`app/schemas/`) define Pydantic request/response shapes, routers (`app/routers/`) contain endpoint logic.

**Auth** (`app/routers/auth.py`): JWT via `python-jose` (HS256, 24 h expiry). `POST /auth/login` returns a `TokenResponse` with `access_token` + `user`. `GET /auth/me` reads the `Authorization: Bearer <token>` header directly (not FastAPI's `OAuth2PasswordBearer`) and returns `UserOut`. Passwords hashed with passlib bcrypt.

**Notifications** (`app/notifications/push.py`): submits privacy-minimized messages
to Expo, parses tickets, and records minimum attempt status. It does not poll Expo
receipts or prove phone delivery.

**Deployment**: Render.com via `render.yaml`. Build command is `pip install -r requirements.txt`; `DATABASE_URL` and `SECRET_KEY` are injected as env vars.

**Per-room alerts** (`classroom_teachers`, migration 0017): a teacher (`role=staff`) sees only alerts
of their assigned classrooms (`scope_alert_query`, also for `/alerts/analytics/*`); admins and
counselors see the whole school. Push: candidates are the room's teachers plus the school's counselors
and admins at every level; each one's own `notify_high` (HIGH/`action_needed`) / `notify_medium` /
`notify_low` decides (migration 0028, `GET/PATCH /me/notification-settings`; role defaults teacher
off/on/on, counselor off/off/on, admin off/off/off); `needs_review` never; school `push_levels` is
ignored. `acknowledged_by`/`acknowledged_at` are set on the
first review out of `active`. `PUT /users/{id}/classrooms` replaces a teacher's rooms (audited
`ASSIGN_TEACHER_CLASSROOMS`); classroom responses list `teachers`.

**Password reset**: `POST /users/{id}/reset-password` (admins; super admins inside a school) sets a
generated temporary password, returned once, with `must_change_password=true` (audited
`RESET_PASSWORD`, never the password). Nobody resets a super admin or themselves here.

**Device config**: `GET /devices/me/config` also lists `disabled_terms` (the school's turned-off
global words), so the edge can drop them from its built-in lists too.

**QR device setup** (`app/routers/device_claims.py`, migration 0018): `claim_state` is
unclaimed → claimed → active (disabled = `is_active=false`; `status` also reports `removed`).
`POST /devices/provision` (super admin) makes unclaimed boxes and returns each box's setup code,
box secret and QR payload (`echosense://claim?d=<code>&c=<setup code>`) once; only hashes are
stored. `POST /classrooms/{id}/devices/claim` (school admin, or super admin) binds a box to the
room. `POST /devices/activate` (the box, no auth header) needs device code + setup code + box
secret; it answers 202 waiting until claimed, then mints the device key, returns it once and
clears both codes. `/devices/{id}/move` (same school only), `/remove` (revokes the key, detaches;
needs a super-admin `/reset` before reuse) and `/reset` (new codes, key revoked) are audited.
Wrong codes are throttled per device, user and IP (`DEVICE_CLAIM_*` settings).
Key auth (`authenticate_edge_device`) accepts only `claim_state='active'` devices.

**Incident updates** (migration 0031): `POST /alerts/{event_id}/update` (device auth; update id from the first of
`Update-Id`, `X-EchoSense-Update-Id`, `Idempotency-Key`, required) updates an alert from the same device only (404 otherwise): merges
`added_terms`/`added_evidence`, sets `occurrence_count`, raises `severity` only when higher,
sets `update_reason`/`updated_at`. A repeated `Update-Id` (table `alert_updates`) changes nothing.
After the commit, in the background: activity log `UPDATE_ALERT`, SSE `alert.updated` (full alert
state) to everyone who can see the alert, and a push only when severity went up (never for
`needs_review`).

**Self-signup** (migration 0032): `users.full_name` (nullable, 120), `users.account_status`
(`active` | `pending_approval` | `rejected`), `schools.join_code` (8 chars, unique; school admins
read/regenerate via `/schools/{id}/join-code[/regenerate]`). `POST /auth/signup` (public, throttled
per IP and email, `SIGNUP_*` settings) creates role `pending`, unverified, and emails a 24 h single-use
verify link (`/verify-email?token=`, consumed by `POST /auth/verify-email`). Pending users can log in;
`get_current_user` answers 403 `approval_pending` everywhere except `/auth/me`, change-password and
their own notifications. Admins: `GET /users/pending`, `POST /users/{id}/approve` (staff/teacher or
counselor + classroom_ids), `POST /users/{id}/reject`; all audited. `GET /users` lists active only.
