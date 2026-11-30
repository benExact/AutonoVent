"""Private owner order views. There is no public order submission route."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.v1.auth import demand, require_csrf, require_owner
from app.auth.permissions import effective_permissions
from app.models.access import OrderNote
from app.db.session import get_session
from app.models.admin import AdminUser
from app.models.auth import AdminSession
from app.models.email_notification import EmailNotification
from app.models.order import Order
from app.models.payment import Payment
from app.orders.pdf import document_filename, render_order_pdf
from app.core.config import get_settings
from app.notifications.compose import DEFAULTS, TemplateError
from app.notifications.service import retry_notification
from app.orders.service import (
    OrderValidationError,
    allowed_fulfilment_statuses,
    get_order,
    latest_payment_identity,
    list_orders,
    order_summary,
    update_fulfilment_status,
)
from app.schemas.order import (
    FulfilmentUpdate,
    OrderDetail,
    OrderItemView,
    OrderListItem,
    OrderListResponse,
    OrderNoteView,
    OrderNoteWrite,
    OrderSummary,
    StatusEventView,
)

router = APIRouter()
UNAVAILABLE = "Orders are temporarily unavailable."


def _list_item(order: Order, *, reveal_customer: bool) -> OrderListItem:
    return OrderListItem(
        id=order.id,
        order_number=order.order_number,
        created_at=order.created_at,
        customer_name=order.customer_name,
        customer_email=order.customer_email if reveal_customer else "",
        fulfilment_status=order.fulfilment_status,
        payment_status=order.payment_status,
        currency=order.currency,
        total_cents=order.total_cents,
        is_simulation=order.is_simulation,
    )


def _detail(session: Session, order: Order, permissions: set[str]) -> OrderDetail:
    events = sorted(order.status_events, key=lambda event: (event.created_at, str(event.id)))
    items = sorted(order.items, key=lambda item: (item.product_name, str(item.id)))
    provider, reference = latest_payment_identity(session, order.id)
    reveal = "orders.view_customer_details" in permissions
    statuses = allowed_fulfilment_statuses(order.fulfilment_status) if "orders.update_status" in permissions else []
    if "orders.cancel" not in permissions:
        statuses = [status for status in statuses if status != "cancelled"]
    notes = session.scalars(select(OrderNote).where(OrderNote.order_id == order.id).order_by(OrderNote.created_at, OrderNote.id)).all()
    detail = OrderDetail(
        **_list_item(order, reveal_customer=reveal).model_dump(),
        customer_phone=order.customer_phone,
        subtotal_cents=order.subtotal_cents,
        shipping_cents=order.shipping_cents,
        delivery_name=order.delivery_name,
        delivery_line1=order.delivery_line1,
        delivery_line2=order.delivery_line2,
        delivery_suburb=order.delivery_suburb,
        delivery_city=order.delivery_city,
        delivery_region=order.delivery_region,
        delivery_postal_code=order.delivery_postal_code,
        delivery_country=order.delivery_country,
        payment_reference=reference,
        payment_provider=provider,
        shipping_provider=order.shipping_provider,
        shipping_service_code=order.shipping_service_code,
        shipping_quote_reference=order.shipping_quote_reference,
        terms_accepted=order.terms_accepted,
        terms_accepted_at=order.terms_accepted_at,
        terms_version=order.terms_version,
        items=[
            OrderItemView(
                product_name=item.product_name,
                sku=item.sku,
                quantity=item.quantity,
                unit_price_cents=item.unit_price_cents,
                line_total_cents=item.line_total_cents,
                price_is_demo=item.price_is_demo,
            )
            for item in items
        ],
        status_events=[
            StatusEventView(
                field_name=event.field_name,
                from_status=event.from_status,
                to_status=event.to_status,
                actor=event.actor,
                created_at=event.created_at,
            )
            for event in events
        ],
        allowed_fulfilment_statuses=statuses,
        notes=[OrderNoteView(author=note.author, body=note.body, created_at=note.created_at) for note in notes],
        can_add_notes="orders.add_notes" in permissions,
    )
    if not reveal:
        detail.customer_phone = None
        detail.delivery_name = None
        detail.delivery_line1 = None
        detail.delivery_line2 = None
        detail.delivery_suburb = None
        detail.delivery_city = None
        detail.delivery_region = None
        detail.delivery_postal_code = None
        detail.delivery_country = None
    return detail


@router.get("/orders/summary", response_model=OrderSummary)
def summary(
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> OrderSummary:
    owner, _row = principal
    demand(session, owner, "dashboard.view")
    try:
        total, payment, fulfilment = order_summary(session)
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    return OrderSummary(orders=total, payment=payment, fulfilment=fulfilment)


@router.get("/orders", response_model=OrderListResponse)
def orders(
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    fulfilment_status: str | None = None,
    payment_status: str | None = None,
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> OrderListResponse:
    owner, _row = principal
    demand(session, owner, "orders.view")
    reveal = "orders.view_customer_details" in effective_permissions(session, owner)
    try:
        rows, total = list_orders(
            session,
            limit=limit,
            offset=offset,
            fulfilment_status=fulfilment_status,
            payment_status=payment_status,
        )
    except OrderValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    return OrderListResponse(orders=[_list_item(row, reveal_customer=reveal) for row in rows], total=total, limit=limit, offset=offset)


@router.get("/orders/{order_id}", response_model=OrderDetail)
def order_detail(
    order_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> OrderDetail:
    owner, _row = principal
    demand(session, owner, "orders.view")
    try:
        order = get_order(session, order_id)
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    if order is None:
        raise HTTPException(status_code=404, detail="The order does not exist.")
    return _detail(session, order, effective_permissions(session, owner))


@router.get("/orders/{order_id}/document")
def order_document(
    order_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> Response:
    owner, _row = principal
    demand(session, owner, "orders.export", "orders.view_customer_details")
    try:
        order = get_order(session, order_id)
        payments = list(session.scalars(select(Payment).where(Payment.order_id == order_id))) if order is not None else []
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    if order is None:
        raise HTTPException(status_code=404, detail="The order does not exist.")
    filename = document_filename(order.order_number)
    return Response(
        content=render_order_pdf(order, payments),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.patch("/orders/{order_id}/fulfilment", response_model=OrderDetail)
def change_fulfilment(
    order_id: uuid.UUID,
    body: FulfilmentUpdate,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> OrderDetail:
    owner, _row = principal
    if body.status == "cancelled":
        demand(session, owner, "orders.cancel")
    else:
        demand(session, owner, "orders.update_status")
    try:
        update_fulfilment_status(session, order_id, body.status, owner.email)
        order = get_order(session, order_id)
    except OrderValidationError as exc:
        status_code = 404 if str(exc) == "The order does not exist." else 422
        raise HTTPException(status_code=status_code, detail=str(exc)) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    if order is None:
        raise HTTPException(status_code=404, detail="The order does not exist.")
    return _detail(session, order, effective_permissions(session, owner))


@router.post("/orders/{order_id}/notes", response_model=OrderDetail)
def add_note(
    order_id: uuid.UUID,
    body: OrderNoteWrite,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> OrderDetail:
    owner, _row = principal
    demand(session, owner, "orders.add_notes")
    text = " ".join(body.body.split())
    if not text:
        raise HTTPException(status_code=422, detail="Enter a note.")
    try:
        order = get_order(session, order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="The order does not exist.")
        session.add(OrderNote(order_id=order.id, author=owner.email, body=text[:2000]))
        session.commit()
        order = get_order(session, order_id)
    except HTTPException:
        raise
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    if order is None:
        raise HTTPException(status_code=404, detail="The order does not exist.")
    return _detail(session, order, effective_permissions(session, owner))


def _notification_view(row: EmailNotification) -> dict:
    label = DEFAULTS.get(row.template_key or "", {}).get("label", row.kind.replace("_", " "))
    limit = get_settings().email_max_attempts
    return {
        "id": row.id,
        "template_key": row.template_key,
        "label": label,
        "recipient": row.recipient,
        "subject": row.subject,
        "status": row.status,
        "attempt_count": row.attempt_count,
        "max_attempts": limit,
        "last_error": row.last_error,
        "created_at": row.created_at,
        "accepted_at": row.accepted_at,
        "can_retry": row.status != "accepted",
    }


@router.get("/orders/{order_id}/notifications")
def list_order_notifications(
    order_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "email_notifications.view")
    order = get_order(session, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="The order does not exist.")
    rows = session.scalars(
        select(EmailNotification)
        .where(EmailNotification.order_id == order.id)
        .order_by(EmailNotification.created_at, EmailNotification.id)
    ).all()
    return {"notifications": [_notification_view(row) for row in rows]}


@router.post("/orders/{order_id}/notifications/{notification_id}/retry")
def retry_order_notification(
    order_id: uuid.UUID,
    notification_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "email_notifications.edit")
    order = get_order(session, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="The order does not exist.")
    try:
        row = retry_notification(session, order, notification_id)
    except TemplateError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail=UNAVAILABLE) from None
    return _notification_view(row)
