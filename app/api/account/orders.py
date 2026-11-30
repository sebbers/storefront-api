"""Account order history: list (keyset) and detail with license keys and downloads."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query

from app.auth.deps import User
from app.deps import DB
from app.errors import AppError
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.schemas.common import Address, ErrorResponse, Page
from app.schemas.orders import OrderDetailOut, OrderItemOut, OrderRefundOut, OrderSummaryOut, PaymentOut
from app.services import checkout as checkout_service

router = APIRouter(prefix="/account/orders", tags=["account"])


def _after(cursor: str | None) -> tuple[datetime, int] | None:
    values = decode_cursor(cursor)
    if values is None:
        return None
    try:
        created_at, order_id = values
        return datetime.fromisoformat(created_at), int(order_id)
    except (ValueError, TypeError) as exc:
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after") from exc


@router.get("", operation_id="listAccountOrders", response_model=Page[OrderSummaryOut])
def list_orders(
    db: DB,
    user: User,
    after: Annotated[str | None, Query()] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[OrderSummaryOut]:
    """Newest first. Pass `next_cursor` back as `after` for the next page."""
    n = clamp_limit(limit, default=20)
    rows = checkout_service.list_orders(db, user.id, limit=n + 1, after=_after(after))
    page = rows[:n]
    items = [
        OrderSummaryOut(
            number=r.number,
            status=r.status,
            total_cents=r.total_cents,
            currency=r.currency,
            item_count=r.item_count,
            created_at=r.created_at,
            paid_at=r.paid_at,
        )
        for r in page
    ]
    next_cursor = encode_cursor(page[-1].created_at.isoformat(), page[-1].id) if len(rows) > n else None
    return Page[OrderSummaryOut](items=items, next_cursor=next_cursor)


@router.get(
    "/{number}",
    operation_id="getAccountOrder",
    response_model=OrderDetailOut,
    responses={404: {"model": ErrorResponse}},
)
def get_order(number: str, db: DB, user: User) -> OrderDetailOut:
    d = checkout_service.order_detail(db, user.id, number)
    o = d.order
    return OrderDetailOut(
        number=o.number,
        kind=o.kind,
        status=o.status,
        currency=o.currency,
        subtotal_cents=o.subtotal_cents,
        discount_cents=o.discount_cents,
        tax_cents=o.tax_cents,
        total_cents=o.total_cents,
        billing_address=Address.model_validate(o.billing_address) if o.billing_address else None,
        created_at=o.created_at,
        paid_at=o.paid_at,
        items=[
            OrderItemOut(
                id=i.id,
                product_id=i.product_id,
                product_name=i.product_name,
                price_kind=i.price_kind,
                unit_amount_cents=i.unit_amount_cents,
                quantity=i.quantity,
                discount_cents=i.discount_cents,
                tax_cents=i.tax_cents,
                line_total_cents=i.line_total_cents,
                license_keys=d.keys.get(i.id, []),
                download_url=i.download_url if d.show_deliverables else None,
            )
            for i in d.items
        ],
        payments=[
            PaymentOut(
                provider=p.provider,
                status=p.status,
                amount_cents=p.amount_cents,
                currency=p.currency,
                failure_code=p.failure_code,
                failure_message=p.failure_message,
                created_at=p.created_at,
            )
            for p in d.payments
        ],
        refunds=[
            OrderRefundOut(
                amount_cents=r.amount_cents,
                currency=o.currency,
                status=r.status,
                reason=r.reason,
                created_at=r.created_at,
            )
            for r in d.refunds
        ],
        license_keys_pending=d.keys_pending,
    )
