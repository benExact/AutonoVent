"""Owner configuration for sender details and order notification templates.

The Resend API key is read from the server environment and is never returned.
"""

import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.v1.auth import demand, require_csrf, require_owner
from app.auth.access import record_event
from app.core.config import get_settings
from app.db.session import get_session
from app.models.admin import AdminUser
from app.models.auth import AdminSession
from app.models.email_notification import EmailNotification
from app.models.email_settings import EmailSettings, EmailTemplate
from app.notifications.compose import DEFAULTS, PLACEHOLDERS, TemplateError, fill, profile, render_preview, sample_values, stored_template
from app.notifications.transport import EmailDeliveryError, OutgoingEmail, build_transport

router = APIRouter()
_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class SettingsWrite(BaseModel):
    from_name: str = Field(min_length=1, max_length=80)
    from_email: str = Field(default="", max_length=254)
    reply_to: str = Field(default="", max_length=254)
    support_email: str = Field(default="", max_length=254)


class TemplateWrite(BaseModel):
    enabled: bool
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)


class TestWrite(BaseModel):
    recipient: str = Field(min_length=3, max_length=254)


def _address(value: str, label: str) -> str:
    text = value.strip()
    if any(char in text for char in "\r\n\x00"):
        raise HTTPException(status_code=422, detail=f"The {label} is not a valid email address.")
    if not text:
        return ""
    if len(text) > 254 or _EMAIL.fullmatch(text) is None:
        raise HTTPException(status_code=422, detail=f"The {label} is not a valid email address.")
    return text


def _domain(value: str) -> str:
    text = value.strip()
    if "<" in text and text.endswith(">"):
        text = text[text.rfind("<") + 1 : -1].strip()
    if "@" not in text:
        return ""
    return text.rsplit("@", 1)[1].lower()


def _settings_view(session: Session) -> dict:
    settings = get_settings()
    row = profile(session)
    from_email = "" if row is None else row.from_email
    verified = True
    note = "The sender address uses the address configured for this server."
    if settings.email_transport == "resend":
        expected = _domain(settings.email_from)
        chosen = _domain(from_email) if from_email else expected
        verified = bool(expected) and chosen == expected
        note = (
            f"Resend will only accept a sender on {expected}."
            if expected
            else "Resend is selected, but EMAIL_FROM does not contain a domain."
        )
    elif from_email:
        verified = False
        note = "This server is not using Resend, so the sender domain is not checked against a verified domain."
    effective = settings.email_from
    if row is not None and row.from_email:
        effective = f"{row.from_name} <{row.from_email}>"
    return {
        "from_name": "Omniprod" if row is None else row.from_name,
        "from_email": from_email,
        "reply_to": "" if row is None else row.reply_to,
        "support_email": "" if row is None else row.support_email,
        "effective_from": effective,
        "sender_verified": verified,
        "verification_note": note,
    }


def _provider_view(session: Session) -> dict:
    settings = get_settings()
    key = settings.resend_api_key.strip()
    hint = ""
    if key:
        hint = f"Configured, ending {key[-4:]}" if len(key) >= 8 else "Configured"
    last_accepted = session.scalar(select(func.max(EmailNotification.accepted_at)))
    last_failed = session.scalar(
        select(func.max(EmailNotification.created_at)).where(EmailNotification.status == "failed")
    )
    return {
        "provider": settings.email_transport,
        "api_key_configured": bool(key),
        "api_key_hint": hint,
        "sender_domain": _domain(settings.email_from),
        "last_accepted_at": last_accepted,
        "last_failed_at": last_failed,
    }


def _template_view(session: Session, key: str) -> dict:
    copy = stored_template(session, key)
    return {
        "key": copy.key,
        "label": copy.label,
        "enabled": copy.enabled,
        "subject": copy.subject,
        "body": copy.body,
        "placeholders": [{"token": name, "description": text} for name, text in PLACEHOLDERS],
    }


@router.get("/email/settings")
def read_email_settings(
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "settings.view")
    return _settings_view(session)


@router.put("/email/settings")
def write_email_settings(
    body: SettingsWrite,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "settings.edit")
    from_email = _address(body.from_email, "sender email address")
    reply_to = _address(body.reply_to, "reply-to address")
    support = _address(body.support_email, "support email address")
    name = " ".join(body.from_name.split())
    if not name or any(char in name for char in "\r\n<>"):
        raise HTTPException(status_code=422, detail="Enter a sender name without an email address.")
    settings = get_settings()
    if settings.email_transport == "resend" and from_email:
        expected = _domain(settings.email_from)
        if not expected or _domain(from_email) != expected:
            raise HTTPException(
                status_code=422,
                detail="The sender address must use the same domain as the verified Resend sender.",
            )
    row = profile(session)
    if row is None:
        row = EmailSettings(id=1)
        session.add(row)
    row.from_name = name
    row.from_email = from_email
    row.reply_to = reply_to
    row.support_email = support
    row.updated_at = datetime.now(timezone.utc)
    record_event(
        session,
        actor=owner,
        subject=owner,
        action="email_settings_updated",
        new_value={"from_name": name, "from_email": from_email, "reply_to": reply_to, "support_email": support},
    )
    try:
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(status_code=503, detail="The email settings could not be saved.") from None
    return _settings_view(session)


@router.get("/email/provider")
def read_provider(
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "settings.view")
    return _provider_view(session)


@router.get("/email/templates")
def read_templates(
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "email_notifications.view")
    return {"templates": [_template_view(session, key) for key in DEFAULTS]}


@router.put("/email/templates/{key}")
def write_template(
    key: str,
    body: TemplateWrite,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "email_notifications.edit")
    if key not in DEFAULTS:
        raise HTTPException(status_code=404, detail="That email template does not exist.")
    subject = " ".join(body.subject.split())
    if not subject or any(char in body.subject for char in "\r\n"):
        raise HTTPException(status_code=422, detail="Enter an email subject on one line.")
    try:
        fill(body.body, sample_values(session, key))
        fill(subject, sample_values(session, key))
    except TemplateError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    row = session.get(EmailTemplate, key)
    if row is None:
        row = EmailTemplate(key=key, label=DEFAULTS[key]["label"])
        session.add(row)
    row.enabled = body.enabled
    row.subject = subject
    row.body = body.body.strip()
    row.label = DEFAULTS[key]["label"]
    record_event(
        session,
        actor=owner,
        subject=owner,
        action="email_template_updated",
        new_value={"key": key, "enabled": body.enabled, "subject": subject},
    )
    try:
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(status_code=503, detail="The email template could not be saved.") from None
    return _template_view(session, key)


@router.post("/email/templates/{key}/preview")
def preview_template(
    key: str,
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "email_notifications.test")
    if key not in DEFAULTS:
        raise HTTPException(status_code=404, detail="That email template does not exist.")
    try:
        subject, text, html_body = render_preview(session, key)
    except TemplateError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"subject": subject, "text": text, "html": html_body}


@router.post("/email/templates/{key}/test")
def send_test(
    key: str,
    body: TestWrite,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "email_notifications.test")
    if key not in DEFAULTS:
        raise HTTPException(status_code=404, detail="That email template does not exist.")
    recipient = _address(body.recipient, "test recipient")
    if not recipient:
        raise HTTPException(status_code=422, detail="Enter a test recipient.")
    try:
        subject, text, html_body = render_preview(session, key)
    except TemplateError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    settings = get_settings()
    from app.notifications.compose import sender_header

    from_address, reply_to = sender_header(session, settings)
    try:
        build_transport(settings).send(
            OutgoingEmail(
                recipient=recipient,
                subject=subject,
                text_body=text,
                html_body=html_body,
                from_address=from_address,
                reply_to=reply_to,
            )
        )
    except EmailDeliveryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return {"status": "accepted"}
