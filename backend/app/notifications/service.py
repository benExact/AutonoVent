"""Queue customer emails with the order change, then deliver them after commit."""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.models.email_notification import EmailNotification
from app.models.order import Order, OrderStatusEvent
from app.models.shipment import Shipment
from app.notifications.compose import TemplateError, render_order_email, sender_header
from app.notifications.transport import EmailDeliveryError, OutgoingEmail, build_transport

logger = logging.getLogger("autonovent.email")


def queue_payment_confirmation(session: Session, order: Order, settings: Settings) -> None:
    if order.payment_status != "paid":
        return
    key = f"payment-confirmed:{order.id}"
    if session.scalar(select(EmailNotification.id).where(EmailNotification.dedupe_key == key)) is not None:
        return
    rendered = _render_quietly(session, "payment_confirmed", order, None, order.created_at, settings)
    if rendered is None:
        return
    subject, text, html_body = rendered
    session.add(
        EmailNotification(
            order_id=order.id,
            kind="payment_confirmation",
            template_key="payment_confirmed",
            dedupe_key=key,
            recipient=order.customer_email,
            subject=subject,
            text_body=text,
            html_body=html_body,
            status="queued",
        )
    )


def queue_fulfilment_update(session: Session, order: Order, event: OrderStatusEvent, settings: Settings) -> None:
    if event.field_name != "fulfilment_status" or event.from_status == event.to_status:
        return
    key = f"fulfilment:{event.id}"
    if session.scalar(select(EmailNotification.id).where(EmailNotification.dedupe_key == key)) is not None:
        return
    shipment = session.scalar(select(Shipment).where(Shipment.order_id == order.id).order_by(Shipment.created_at.desc()).limit(1))
    updated_at = event.created_at or datetime.now(timezone.utc)
    if event.to_status not in {"processing", "packed", "shipped", "delivered", "cancelled"}:
        return
    rendered = _render_quietly(session, event.to_status, order, shipment, updated_at, settings)
    if rendered is None:
        return
    subject, text, html_body = rendered
    session.add(
        EmailNotification(
            order_id=order.id,
            kind="fulfilment_update",
            template_key=event.to_status,
            dedupe_key=key,
            recipient=order.customer_email,
            subject=subject,
            text_body=text,
            html_body=html_body,
            status="queued",
        )
    )


def _render_quietly(session: Session, key: str, order: Order, shipment: Shipment | None, updated_at: datetime, settings: Settings):
    try:
        return render_order_email(session, key, order, shipment, updated_at, settings)
    except TemplateError:
        logger.warning("Order %s notification %s was not queued because the template could not be rendered.", order.id, key)
        return None


def _due(now: datetime):
    waiting = or_(EmailNotification.next_attempt_at.is_(None), EmailNotification.next_attempt_at <= now)
    return or_(
        EmailNotification.status == "queued",
        and_(EmailNotification.status == "failed", waiting),
        and_(
            EmailNotification.status == "sending",
            EmailNotification.next_attempt_at.is_not(None),
            EmailNotification.next_attempt_at <= now,
        ),
    )


def _backoff(attempt: int) -> timedelta:
    minutes = min(2 ** max(attempt - 1, 0), 60)
    return timedelta(minutes=minutes)


def deliver_pending(session: Session, settings: Settings | None = None) -> int:
    active = settings or get_settings()
    now = datetime.now(timezone.utc)
    rows = session.scalars(
        select(EmailNotification)
        .where(EmailNotification.attempt_count < active.email_max_attempts, _due(now))
        .order_by(EmailNotification.created_at, EmailNotification.id)
    ).all()
    transport = build_transport(active)
    from_address, reply_to = sender_header(session, active)
    delivered = 0
    for row in rows:
        if not row.html_body or not row.text_body:
            continue
        row.attempt_count += 1
        row.status = "sending"
        row.next_attempt_at = now + timedelta(minutes=2)
        session.commit()
        try:
            receipt = transport.send(
                OutgoingEmail(
                    recipient=row.recipient,
                    subject=row.subject,
                    text_body=row.text_body,
                    html_body=row.html_body,
                    from_address=from_address,
                    reply_to=reply_to,
                )
            )
        except EmailDeliveryError as exc:
            row.status = "failed"
            row.provider = transport.name
            row.last_error = str(exc)[:300]
            row.next_attempt_at = datetime.now(timezone.utc) + _backoff(row.attempt_count)
            logger.warning("Email notification %s was not accepted.", row.id)
        else:
            row.status = "accepted"
            row.provider = receipt.provider
            row.provider_message_id = receipt.message_id
            row.accepted_at = datetime.now(timezone.utc)
            row.next_attempt_at = None
            row.last_error = None
            delivered += 1
        session.commit()
    return delivered


def retry_notification(session: Session, order: Order, notification_id: uuid.UUID) -> EmailNotification:
    row = session.get(EmailNotification, notification_id)
    if row is None or row.order_id != order.id:
        raise TemplateError("That notification does not exist.")
    if row.status == "accepted":
        raise TemplateError("That notification has already been accepted.")
    settings = get_settings()
    key = row.template_key or ("payment_confirmed" if row.kind == "payment_confirmation" else "")
    if key:
        shipment = session.scalar(select(Shipment).where(Shipment.order_id == order.id).order_by(Shipment.created_at.desc()).limit(1))
        rendered = render_order_email(session, key, order, shipment, datetime.now(timezone.utc), settings)
        if rendered is None:
            raise TemplateError("Turn the notification on before sending it again.")
        row.subject, row.text_body, row.html_body = rendered
        row.template_key = key
    if not row.text_body or not row.html_body:
        raise TemplateError("That notification cannot be sent again.")
    if row.attempt_count >= settings.email_max_attempts:
        row.attempt_count = settings.email_max_attempts - 1
    row.status = "queued"
    row.next_attempt_at = None
    row.last_error = None
    session.commit()
    release_notifications(session)
    session.refresh(row)
    return row


def release_notifications(session: Session) -> None:
    if session.in_transaction():
        session.commit()
    fresh = Session(bind=session.get_bind(), expire_on_commit=False)
    try:
        deliver_pending(fresh)
    except Exception as exc:
        logger.warning("Email dispatch stopped before every queued notification was attempted (%s).", exc.__class__.__name__)
        fresh.rollback()
    finally:
        fresh.close()
