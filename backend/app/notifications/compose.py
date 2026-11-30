"""Render order notification templates. Customer content is escaped before it is emailed."""

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.email_settings import EmailSettings, EmailTemplate
from app.models.order import Order
from app.models.shipment import Shipment
from app.notifications.messages import fulfilment_update, payment_confirmation

PLACEHOLDERS = (
    ("customer_name", "The name saved with the order."),
    ("order_number", "The order reference shown to the customer."),
    ("order_date", "The date the order was placed."),
    ("order_total", "The order total, including delivery."),
    ("order_status", "The status this email is about."),
    ("tracking_number", "The parcel tracking number, when one has been saved."),
    ("tracking_url", "A tracking link, when one has been saved. Shipments currently store a tracking number only."),
    ("company_name", "The sender name from email settings."),
    ("support_email", "The support address from email settings."),
)
OPTIONAL = frozenset({"tracking_number", "tracking_url", "support_email"})
TEMPLATE_KEYS = (
    "payment_confirmed",
    "processing",
    "packed",
    "shipped",
    "delivered",
    "cancelled",
)

DEFAULTS: dict[str, dict[str, str]] = {
    "payment_confirmed": {
        "label": "Order confirmed",
        "subject": "Your Omniprod order has been confirmed",
        "body": "Thank you for your order, {{customer_name}}. We have received order {{order_number}} and are preparing it for processing.",
    },
    "processing": {
        "label": "Processing",
        "subject": "Your Omniprod order is being processed",
        "body": "Good news, {{customer_name}}. We have started processing order {{order_number}} and will keep you updated as it progresses.",
    },
    "packed": {
        "label": "Packed",
        "subject": "Your Omniprod order has been packed",
        "body": "Hello {{customer_name}}. Order {{order_number}} has been packed and is ready for shipment. We will notify you when it has been handed over for delivery.",
    },
    "shipped": {
        "label": "Shipped",
        "subject": "Your Omniprod order has been shipped",
        "body": "Hello {{customer_name}}. Order {{order_number}} is on its way. Your parcel has been handed over for delivery.\nTracking number: {{tracking_number}}",
    },
    "delivered": {
        "label": "Delivered",
        "subject": "Your Omniprod order has been delivered",
        "body": "Hello {{customer_name}}. Order {{order_number}} has been marked as delivered. We hope you enjoy your purchase. Thank you for shopping with Omniprod.",
    },
    "cancelled": {
        "label": "Cancelled",
        "subject": "Your Omniprod order has been cancelled",
        "body": "Hello {{customer_name}}. Order {{order_number}} has been cancelled. Please contact us if you have any questions about your order or refund.\nSupport: {{support_email}}",
    },
}

_TOKEN = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")


class TemplateError(Exception):
    """A template contains a placeholder this order cannot fill."""


@dataclass(frozen=True)
class TemplateCopy:
    key: str
    label: str
    enabled: bool
    subject: str
    body: str


def defaults() -> list[TemplateCopy]:
    return [
        TemplateCopy(key=key, label=item["label"], enabled=True, subject=item["subject"], body=item["body"])
        for key, item in DEFAULTS.items()
    ]


def stored_template(session: Session, key: str) -> TemplateCopy:
    if key not in DEFAULTS:
        raise TemplateError("That email template is not recognised.")
    row = session.get(EmailTemplate, key)
    base = DEFAULTS[key]
    if row is None:
        return TemplateCopy(key=key, label=base["label"], enabled=True, subject=base["subject"], body=base["body"])
    return TemplateCopy(key=key, label=row.label, enabled=row.enabled, subject=row.subject, body=row.body)


def profile(session: Session) -> EmailSettings | None:
    return session.get(EmailSettings, 1)


def company_name(session: Session) -> str:
    row = profile(session)
    if row is not None and row.from_name.strip():
        return row.from_name.strip()
    return "Omniprod"


def support_address(session: Session) -> str:
    row = profile(session)
    if row is None:
        return ""
    return row.support_email.strip()


def sender_header(session: Session, settings: Settings) -> tuple[str, str]:
    """Return the From header and reply-to address. An empty reply-to is omitted."""
    row = profile(session)
    reply = ""
    if row is not None and row.reply_to.strip():
        reply = row.reply_to.strip()
    if row is not None and row.from_email.strip():
        name = row.from_name.strip() or "Omniprod"
        return f"{name} <{row.from_email.strip()}>", reply
    return settings.email_from, reply


def sample_values(session: Session, key: str) -> dict[str, str]:
    label = DEFAULTS[key]["label"]
    return {
        "customer_name": "Amina Nkosi",
        "order_number": "OP-1042",
        "order_date": "30 November 2026, 08:00 UTC",
        "order_total": "R2,499.00",
        "order_status": label,
        "tracking_number": "TRK123456" if key == "shipped" else "",
        "tracking_url": "",
        "company_name": company_name(session),
        "support_email": support_address(session) or "support@omniprod.co.za",
    }


def order_values(session: Session, key: str, order: Order, shipment: Shipment | None, updated_at: datetime) -> dict[str, str]:
    from app.notifications.messages import _money, _when

    tracking = ""
    if shipment is not None and shipment.tracking_number:
        tracking = shipment.tracking_number.strip()
    label = DEFAULTS.get(key, {}).get("label", key.replace("_", " "))
    return {
        "customer_name": order.customer_name,
        "order_number": order.order_number,
        "order_date": _when(order.created_at),
        "order_total": _money(order.total_cents),
        "order_status": label,
        "tracking_number": tracking,
        "tracking_url": "",
        "company_name": company_name(session),
        "support_email": support_address(session),
    }


def fill(template: str, values: dict[str, str]) -> str:
    kept: list[str] = []
    for line in template.splitlines():
        tokens = _TOKEN.findall(line)
        unknown = [token for token in tokens if token not in values]
        if unknown:
            raise TemplateError("The template uses a placeholder that is not supported.")
        if any(token in OPTIONAL and not values.get(token, "").strip() for token in tokens):
            if all(token in OPTIONAL for token in tokens):
                continue
        kept.append(line)
    text = "\n".join(kept)

    def replace(match: re.Match[str]) -> str:
        return values.get(match.group(1), "")

    rendered = _TOKEN.sub(replace, text).strip()
    if _TOKEN.search(rendered):
        raise TemplateError("The template uses a placeholder that is not supported.")
    return rendered


def render_copy(copy: TemplateCopy, values: dict[str, str]) -> tuple[str, str]:
    if not copy.enabled:
        raise TemplateError("This notification is turned off.")
    return fill(copy.subject, values), fill(copy.body, values)


def render_order_email(
    session: Session,
    key: str,
    order: Order,
    shipment: Shipment | None,
    updated_at: datetime,
    settings: Settings,
) -> tuple[str, str, str] | None:
    copy = stored_template(session, key)
    if not copy.enabled:
        return None
    values = order_values(session, key, order, shipment, updated_at)
    subject, message = render_copy(copy, values)
    if key == "payment_confirmed":
        return payment_confirmation(order, logo_url=settings.email_logo_url, sandbox=order.shipping_provider in {"bobgo", "shiplogic"}, subject=subject, intro=message)
    mentions_tracking = "{{tracking_number}}" in copy.body or "{{tracking_url}}" in copy.body
    return fulfilment_update(
        order,
        key if key != "payment_confirmed" else "processing",
        updated_at,
        shipment,
        logo_url=settings.email_logo_url,
        subject=subject,
        explanation=message,
        include_tracking=not mentions_tracking,
    )


def render_preview(session: Session, key: str) -> tuple[str, str, str]:
    copy = stored_template(session, key)
    values = sample_values(session, key)
    subject = fill(copy.subject, values)
    message = fill(copy.body, values)
    text = "\n".join(["Omniprod", "", message, "", "This is a preview. No email was sent."])
    html_body = (
        "<!DOCTYPE html><html lang=\"en\"><body style=\"margin:0;background:#0B0B0B;color:#F7F8F3;"
        "font-family:Segoe UI,Helvetica,Arial,sans-serif;\"><table role=\"presentation\" width=\"100%\" "
        "style=\"background:#0B0B0B;\"><tr><td align=\"center\" style=\"padding:24px 12px;\">"
        "<table role=\"presentation\" width=\"100%\" style=\"max-width:560px;background:#1F2D1F;border-radius:8px;\">"
        "<tr><td style=\"padding:28px 24px;\"><p style=\"margin:0;letter-spacing:0.08em;\">OMNIPROD</p>"
        f"<h1 style=\"font-size:24px;line-height:1.3;\">{_preview_escape(subject)}</h1>"
        f"<p style=\"line-height:1.5;\">{_preview_escape(message).replace(chr(10), '<br>')}</p>"
        "<p style=\"color:#A3B18A;\">This is a preview. No email was sent.</p></td></tr></table></td></tr></table></body></html>"
    )
    return subject, text, html_body


def _preview_escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
