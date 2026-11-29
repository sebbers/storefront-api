"""Checkout: quote (no side effects), create (idempotent), and the order status poll."""

from typing import Annotated

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from app.api.cart import CartIdent
from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.payments import ProviderDep
from app.schemas.cart import QuoteIn, QuoteLineOut, QuoteOut
from app.schemas.common import ErrorResponse
from app.schemas.orders import CheckoutIn, CheckoutOut, OrderStatusOut
from app.services import checkout as checkout_service

router = APIRouter(prefix="/checkout", tags=["checkout"])


@router.post(
    "/quote",
    operation_id="quoteCheckout",
    response_model=QuoteOut,
    responses={400: {"model": ErrorResponse}, 409: {"model": ErrorResponse}},
)
def quote(body: QuoteIn, db: DB, ident: CartIdent, clock: ClockDep) -> QuoteOut:
    """Subtotal, discount, tax and total for the current cart and a billing address."""
    q = checkout_service.quote(db, ident, address=body.billing_address, now=clock.now())
    return QuoteOut(
        lines=[
            QuoteLineOut(
                price_id=line.price_id,
                product_id=line.product_id,
                product_name=line.product_name,
                quantity=line.quantity,
                unit_amount_cents=line.unit_amount_cents,
                trial_days=line.trial_days,
                subtotal_cents=line.subtotal_cents,
                discount_cents=line.discount_cents,
                tax_cents=line.tax_cents,
                tax_rate_bps=line.tax_rate_bps,
                line_total_cents=line.line_total_cents,
            )
            for line in q.totals.lines
        ],
        subtotal_cents=q.totals.subtotal_cents,
        discount_cents=q.totals.discount_cents,
        tax_cents=q.totals.tax_cents,
        total_cents=q.totals.total_cents,
        currency=q.totals.currency,
        discount_code=q.discount.code if q.discount else None,
        tax_jurisdiction=q.tax.jurisdiction,
    )


@router.post(
    "",
    operation_id="createCheckout",
    status_code=201,
    response_model=CheckoutOut,
    responses={
        400: {"model": ErrorResponse, "description": "cart_empty, idempotency_key_required, discount errors"},
        401: {"model": ErrorResponse},
        409: {
            "model": ErrorResponse,
            "description": "request_in_progress, cart_item_unavailable, order_canceled (a retry resumed an order"
            " that was canceled since: start a new checkout with a new key)",
        },
        422: {"model": ErrorResponse, "description": "idempotency_key_reused, invalid_request"},
        502: {"model": ErrorResponse, "description": "payment_provider_error (safe to retry with the same key)"},
    },
)
def create_checkout(
    body: CheckoutIn,
    db: DB,
    user: User,
    provider: ProviderDep,
    clock: ClockDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Create the pending order and its PaymentIntent (mode "payment") or, when nothing is due
    today because of a free trial, a SetupIntent (mode "setup"); returns the client_secret for
    the Payment Element. A $0 order with nothing to charge later is paid at once (mode "none").
    Retrying with the same Idempotency-Key returns the same order (header
    Idempotent-Replayed: true on a replay)."""
    result = checkout_service.create_checkout(
        db, provider, user, idempotency_key=idempotency_key, address=body.billing_address, now=clock.now()
    )
    content = CheckoutOut.model_validate(result.body).model_dump(mode="json")
    headers = {"Idempotent-Replayed": "true"} if result.replayed else None
    return JSONResponse(content, status_code=result.status_code, headers=headers)


@router.get(
    "/orders/{number}",
    operation_id="getCheckoutOrderStatus",
    response_model=OrderStatusOut,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
)
def order_status(number: str, db: DB, user: User) -> OrderStatusOut:
    """Poll after the Payment Element redirect: pending, paid or failed."""
    order = checkout_service.order_status(db, user.id, number)
    return OrderStatusOut(
        number=order.number,
        status=order.status,
        total_cents=order.total_cents,
        currency=order.currency,
        paid_at=order.paid_at,
    )
