"""Transactional email through Brevo's HTTP API.

Never raises and never logs content, recipients or links: without BREVO_API_KEY the
email is skipped ("email skipped"); a failed send logs only the HTTP status code.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.config import settings

logger = logging.getLogger(__name__)

BREVO_URL = "https://api.brevo.com/v3/smtp/email"
TIMEOUT_SECONDS = 10.0
MANILA = ZoneInfo("Asia/Manila")
IGNORE_NOTE = "If this wasn't you, you can ignore this email."

_templates = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parent.parent / "email_templates"),
    autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=False),
    keep_trailing_newline=True,
)


@dataclass(frozen=True)
class EmailResult:
    status: str  # "sent" | "skipped" | "failed"
    http_status: int | None = None
    message_id: str | None = None


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    html: str
    text: str


def frontend_url(path: str = "") -> str:
    return settings.FRONTEND_URL.rstrip("/") + path


def display_name(email: str) -> str:
    local = (email or "").split("@", 1)[0]
    words = local.replace(".", " ").replace("_", " ").replace("-", " ").split("+")[0].split()
    return " ".join(word.capitalize() for word in words) or "there"


def render(template: str, **context) -> RenderedEmail:
    context.setdefault("ignore_note", IGNORE_NOTE)
    context.setdefault("logo_url", frontend_url("/email-logo.png"))
    context.setdefault("preheader", context.get("heading", ""))
    context.setdefault("button_url", None)
    context.setdefault("expiry_note", None)
    return RenderedEmail(
        subject=context["subject"],
        html=_templates.get_template(f"{template}.html").render(**context),
        text=_templates.get_template(f"{template}.txt").render(**context),
    )


def welcome_activation(
    email: str, temporary_password: str, token: str, school_name: str | None
) -> RenderedEmail:
    return render(
        "welcome_activation",
        subject="Activate your EchoSense account",
        heading="Welcome to EchoSense",
        name=display_name(email),
        school_name=school_name,
        temporary_password=temporary_password,
        button_url=frontend_url(f"/activate?token={token}"),
        button_label="Activate my account",
        expiry_note=(
            "The activation link expires in 24 hours and works once. "
            "The temporary password expires in 72 hours."
        ),
    )


def password_reset(email: str, token: str) -> RenderedEmail:
    return render(
        "password_reset",
        subject="Reset your EchoSense password",
        heading="Reset your password",
        name=display_name(email),
        button_url=frontend_url(f"/reset-password?token={token}"),
        button_label="Reset my password",
        expiry_note="This link expires in 30 minutes and works once.",
    )


def password_changed(email: str, changed_at: datetime) -> RenderedEmail:
    return render(
        "password_changed",
        subject="Your EchoSense password was changed",
        heading="Your password was changed",
        name=display_name(email),
        changed_at=changed_at.astimezone(MANILA).strftime("%B %d, %Y at %I:%M %p (PHT)"),
        button_url=frontend_url("/forgot-password"),
        button_label="Reset my password",
    )


def signup_verification(name: str, token: str, school_name: str | None) -> RenderedEmail:
    return render(
        "signup_verification",
        subject="Verify your EchoSense email",
        heading="Verify your email",
        name=name,
        school_name=school_name,
        button_url=frontend_url(f"/verify-email?token={token}"),
        button_label="Verify my email",
        expiry_note="This link expires in 24 hours and works once.",
    )


ROLE_LABELS = {"staff": "a teacher", "counselor": "a counselor", "admin": "an administrator"}


def account_approved(name: str, role: str, school_name: str | None) -> RenderedEmail:
    return render(
        "account_approved",
        subject="Your EchoSense account was approved",
        heading="Your account was approved",
        name=name,
        school_name=school_name,
        role_label=ROLE_LABELS.get(role, role),
        button_url=frontend_url("/login"),
        button_label="Sign in",
    )


def account_rejected(name: str, school_name: str | None, reason: str | None) -> RenderedEmail:
    return render(
        "account_rejected",
        subject="Your EchoSense sign-up was not approved",
        heading="Your sign-up was not approved",
        name=name,
        school_name=school_name,
        reason=reason,
        ignore_note="",
    )


async def send_email(to_email: str, message: RenderedEmail, *, template: str) -> EmailResult:
    if not settings.BREVO_API_KEY or not settings.EMAIL_FROM:
        logger.info("[EMAIL] email skipped template=%s reason=not_configured", template)
        return EmailResult("skipped")
    payload = {
        "sender": {"name": settings.EMAIL_FROM_NAME or "EchoSense", "email": settings.EMAIL_FROM},
        "to": [{"email": to_email}],
        "subject": message.subject,
        "htmlContent": message.html,
        "textContent": message.text,
        "tags": [template],
    }
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.post(
                BREVO_URL,
                json=payload,
                headers={"api-key": settings.BREVO_API_KEY, "accept": "application/json"},
            )
    except Exception as exc:
        logger.warning("[EMAIL] send failed template=%s reason=%s", template, type(exc).__name__)
        return EmailResult("failed")
    if 200 <= response.status_code < 300:
        try:
            message_id = response.json().get("messageId")
        except Exception:
            message_id = None
        logger.info(
            "[EMAIL] sent template=%s status=%s message_id=%s",
            template,
            response.status_code,
            message_id,
        )
        return EmailResult("sent", response.status_code, message_id)
    logger.warning("[EMAIL] send failed template=%s status=%s", template, response.status_code)
    return EmailResult("failed", response.status_code)
