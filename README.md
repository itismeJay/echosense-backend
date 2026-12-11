# EchoSense Backend

FastAPI + PostgreSQL API for **EchoSense**, a classroom audio-monitoring system. Edge boxes in
classrooms detect flagged speech (e.g. bullying or abusive words) and report events to this API,
which stores alerts, applies school/role scoping, and notifies teachers, counselors and admins
through the web dashboard, mobile push and email.

## Hosted URLs

| Service | URL |
| --- | --- |
| API (Render) | https://echosense-backend-1.onrender.com |
| API docs (Swagger) | https://echosense-backend-1.onrender.com/docs |
| Dashboard + landing page (Vercel) | https://echosense-frontend.vercel.app |

The API runs on Render in the Singapore region, next to its Neon PostgreSQL database in
`ap-southeast-1` (Singapore).

## Repositories

| Repo | Role |
| --- | --- |
| [echosense-edge](https://github.com/itismeJay/echosense-edge) | Classroom edge box (Raspberry Pi): audio capture, speech-to-text, term matching, event upload |
| [echosense-backend](https://github.com/itismeJay/echosense-backend) | This repo: REST API, database schema, notifications, scheduler |
| [echosense-frontend](https://github.com/itismeJay/echosense-frontend) | Web dashboard and landing page |
| [echosense-mobile](https://github.com/itismeJay/echosense-mobile) | React Native/Expo app for teachers, counselors and admins: alerts, real-time notifications, reports, account flows |

## Architecture

```
Edge box ──(device key)──► EchoSense API (FastAPI, Render) ──► Neon PostgreSQL
                                   │
                                   ├─► Dashboard: REST + Server-Sent Events (real-time notifications)
                                   ├─► Mobile: Expo push
                                   ├─► Email: Brevo HTTP API
                                   └─► APScheduler: time-based jobs (unacknowledged-alert reminders)
```

- **Entry point**: `app/main.py` registers all routers and starts the scheduler in the app lifespan.
- **Layers**: `app/models/` (SQLAlchemy ORM), `app/schemas/` (Pydantic), `app/routers/`
  (endpoints), `app/services/` (business logic), `app/notifications/` (Expo push),
  `app/email_templates/` (transactional emails).
- **Database**: async SQLAlchemy + asyncpg. Schema is managed only by Alembic (`alembic/versions/`).

## Features

**Authentication & accounts** (`/auth`, `/users`, `/me`)
- JWT login (HS256, 24 h), `GET /auth/me`, login rate limiting per account and per IP.
- Admin-created accounts with a generated temporary password and forced change on first login
  (`must_change_password`).
- Welcome/activation email, email verification (`email_verified`), resend welcome.
- Forgot/reset password by emailed single-use token; password-changed security email.
- Admin password reset (`POST /users/{id}/reset-password`) returning a one-time temporary password.
- Per-user notification settings (`GET/PATCH /me/notification-settings`) and push-token registration.

**Roles & scoping**
- Super admin (system-wide), school admin, counselor, teacher (`staff`).
- Teachers see only alerts of their assigned classrooms; admins and counselors see the whole school.

**Schools & classrooms** (`/schools`, `/classrooms`, `/school-settings`)
- Multi-school, multi-room management; teacher-to-classroom assignment (`PUT /users/{id}/classrooms`).
- Per-school settings and per-room risk thresholds (room-risk analytics).

**Devices / edge boxes** (`/devices`, `/device/wifi`)
- Super-admin provisioning of unclaimed boxes with setup code, box secret and QR payload.
- QR claim by a school admin, box activation, device key issued once; move, remove, reset, enable,
  disable, rotate key.
- Device heartbeat/status, remote commands with results, OTA push, Wi-Fi status/scan/connect
  (Wi-Fi passwords encrypted at rest).
- `GET /devices/me/config` delivers room settings and disabled terms to the edge.

**Alerts** (`/alerts`)
- Event ingest from authenticated edge devices with severity, evidence and matched terms.
- Incident updates (`POST /alerts/{event_id}/update`; update id in `Update-Id`,
  `X-EchoSense-Update-Id` or `Idempotency-Key`): the same device adds
  terms/evidence, sets the occurrence count and can raise (never lower) severity; live
  `alert.updated` event, push only when severity rises.
- Review workflow (`active` → reviewed outcomes, `needs_review`, `action_needed`), acknowledgement
  tracking.
- Analytics: summary, categories, top words, room risk.

**Dictionary** (`/dictionary`)
- Global and school-specific flagged terms (including Bisaya lexicon), language support, per-school
  disabling of global terms.

**Notifications** (`/notifications`)
- In-app notifications with real-time **SSE** stream (`/notifications/stream`), unread count,
  mark read / read all.
- Expo mobile push, targeted by room and each user's per-severity settings.

**Scheduler**
- APScheduler job that reminds recipients about unacknowledged HIGH alerts (configurable interval and
  threshold).

**Reports** (`/reports`)
- Report generation and summaries with review results; export to PDF and XLSX.

**Activity log / audit trail** (`/audit-logs`, `/logs`, `/system`)
- Append-only activity log of security and admin actions (logins, resets, assignments, device
  actions, exports), plus system/device logs.

**System settings** (`/system-settings`) and health check (`GET /health`).

## Tech stack

Python 3.11 · FastAPI · Uvicorn · SQLAlchemy 2 (async) · asyncpg · Alembic · Pydantic v2 /
pydantic-settings · python-jose (JWT) · passlib/bcrypt · APScheduler · httpx · cryptography
(Fernet) · ReportLab (PDF) · openpyxl (XLSX) · pytest · Ruff · PostgreSQL (Neon in production).

## System requirements

- Python **3.11** (see `.python-version`)
- PostgreSQL **16** (local Docker image `postgres:16-alpine`; Neon in production)
- Docker + Docker Compose (optional, for the local database only; the API itself is not containerized)
- macOS or Linux (helper scripts are bash)

## Install & run

### Quick start (existing PostgreSQL)

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt     # requirements.txt for runtime only
cp .env.example .env    # fill in DATABASE_URL, SECRET_KEY and any secrets you need
.venv/bin/alembic upgrade head
.venv/bin/uvicorn app.main:app --reload
```

### Local stack with Docker PostgreSQL (see `docs/local_development.md`)

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
python3.11 scripts/init_local_env.py   # generates .env.local with random local credentials
./scripts/local_db.sh up               # starts Postgres (compose.yaml) and runs migrations
./scripts/dev.sh                       # starts the API on port 8000
.venv/bin/python scripts/seed_local.py # optional: seed local demo data (API must be running)
```

`./scripts/local_db.sh status` / `down` inspect or stop the local database.

## Database setup

1. Create a PostgreSQL database (Neon project in production, or the local Docker one above).
2. Set `DATABASE_URL` (asyncpg URL) and `ALEMBIC_DATABASE_URL` (sync URL for migrations).
3. Run migrations: `alembic upgrade head`.

The schema is defined by the migrations in [`alembic/versions/`](alembic/versions/) (0001–0030).
Migrations also seed default settings and the default dictionary. `scripts/seed_local.py` seeds a
local development dataset only. Do not run `seed_users.py` outside a disposable local environment.

## Environment variables

Names and purpose only — see `.env.example`. Never commit real values.

| Group | Variable | Purpose |
| --- | --- | --- |
| Database | `DATABASE_URL` | Async (asyncpg) application database URL (required) |
| | `ALEMBIC_DATABASE_URL` | Sync URL used by Alembic migrations |
| | `ECHOSENSE_TEST_DATABASE_URL` | Separate test database (name must contain `test`) |
| | `SQL_ECHO` | Log SQL statements |
| Auth & security | `SECRET_KEY` | JWT signing key (required) |
| | `TRUSTED_PROXY_CIDRS` | Proxies trusted for client IP (rate limiting) |
| | `LOGIN_RATE_LIMIT_ENABLED`, `LOGIN_MAX_FAILURES_PER_ACCOUNT`, `LOGIN_MAX_FAILURES_PER_IP`, `LOGIN_FAILURE_WINDOW_SECONDS` | Login throttling |
| | `DEVICE_CLAIM_RATE_LIMIT_ENABLED`, `DEVICE_CLAIM_MAX_FAILURES_PER_DEVICE`, `DEVICE_CLAIM_MAX_FAILURES_PER_USER`, `DEVICE_CLAIM_MAX_FAILURES_PER_IP`, `DEVICE_CLAIM_FAILURE_WINDOW_SECONDS` | Device claim/activation throttling |
| | `ECHOSENSE_WIFI_SECRET_KEY` | Fernet key encrypting stored Wi-Fi passwords |
| | `ECHOSENSE_ALLOW_ANONYMOUS_EDGE` | Allow unauthenticated edge ingest (keep `false`) |
| Email (Brevo) | `BREVO_API_KEY` | Brevo API key; empty = emails skipped |
| | `EMAIL_FROM`, `EMAIL_FROM_NAME` | Sender address and name |
| | `FRONTEND_URL` | Base URL for links in emails |
| Push | `EXPO_ACCESS_TOKEN` | Expo push access token |
| CORS / app | `ECHOSENSE_CORS_ORIGINS` | Comma-separated allowed origins |
| | `APP_NAME`, `ENVIRONMENT` | App name and environment label |
| Scheduler | `SCHEDULER_ENABLED`, `ALERT_REMINDER_INTERVAL_MINUTES`, `ALERT_REMINDER_THRESHOLD_MINUTES` | Unacknowledged-alert reminder job |
| Testing / ops | `ECHOSENSE_CONTROLLED_TEST_MODE`, `ECHOSENSE_CONTROLLED_TEST_USER_ID`, `ECHOSENSE_ALLOW_TEST_ALERTS` | Controlled test-alert mode (off in production) |
| | `RUN_LEGACY_STARTUP_MAINTENANCE` | Legacy startup maintenance (keep `false`) |
| | `TESTING` | Test-run flag |
| | `ECHOSENSE_SEED_USER_EMAIL`, `ECHOSENSE_SEED_USER_PASSWORD`, `ECHOSENSE_SEED_USER_ROLE` | Local-only `seed_users.py` inputs |

ElevenLabs is not used by this backend; no ElevenLabs variables are read here.

## Testing

```bash
./scripts/test_local.sh          # migrates the test DB, then runs pytest
# or, with ECHOSENSE_TEST_DATABASE_URL set:
.venv/bin/pytest
.venv/bin/ruff check .
```

893 tests (pytest, `asyncio_mode=auto`). Tests require a separate PostgreSQL test database.

## API docs

Interactive Swagger UI at `/docs` (ReDoc at `/redoc`), e.g.
https://echosense-backend-1.onrender.com/docs.

## Deployment

- **Render** (`render.yaml`): build `pip install -r requirements.txt`, pre-deploy
  `python scripts/render_migrate.py` (Alembic upgrade), start
  `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Secrets are set in the Render dashboard.
- **Neon** hosts the production PostgreSQL database.

## Security notes

- Passwords and device keys are hashed with bcrypt; device setup codes and box secrets are stored
  only as hashes and shown once.
- Email verification / password-reset tokens are stored as SHA-256 hashes and are single-use.
- Dashboard-managed Wi-Fi passwords are encrypted at rest (Fernet).
- Login and device-claim attempts are rate limited; edge devices must be `active` with a valid key.
- Role- and school-scoped authorization; append-only activity log (no passwords logged).
- Push payloads are privacy-minimized. `DATABASE_URL` and `SECRET_KEY` have no fallbacks.
- No secrets are committed; `.env*` files are gitignored except the `*.example` templates.

## Team

| Name | Role |
| --- | --- |
| RB Jay Salamanes | System Developer |
| Khirt A. Abapo | Project Manager |
| Dharel Khin C. Melegrito | System Analyst |

BSIT 4B, Institute of Computing, Davao del Norte State College (DNSC).
[TODO: group #, official title, adviser]

## Academic note

EchoSense is an academic capstone project of the Institute of Computing, Davao del Norte State
College (DNSC), 2026.
