"""Admin refunds: issue one (idempotent, partial allowed) and list an order's refunds.

Every route requires an admin (router-level dependency); the service audits every change in
the transaction that makes it.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse

from app.auth.deps import Admin, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.payments import ProviderDep
from app.schemas.common import ErrorResponse
from app.schemas.refunds import OrderRefundsOut, RefundIn, RefundOut
from app.services import refunds as refund_service

router = APIRouter(prefix="/admin/orders", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse},
    403: {"model": ErrorResponse},
    404: {"model": ErrorResponse, "description": "order_not_found"},
}


@router.post(
    "/{order_id}/refunds",
    operation_id="createOrderRefund",
    status_code=201,
    response_model=RefundOut,
    responses={
        **ERRORS,
        400: {"model": ErrorResponse, "description": "idempotency_key_required, idempotency_key_invalid"},
        409: {
            "model": ErrorResponse,
            "description": "order_not_refundable (nothing was charged, or the order isn't paid), request_in_progress",
        },
        422: {
            "model": ErrorResponse,
            "description": "refund_exceeds_remaining, idempotency_key_reused, invalid_request",
        },
        502: {
            "model": ErrorResponse,
            "description": "payment_provider_error (retry with the same key), refund_failed (the provider refused)",
        },
    },
)
def create_refund(
    order_id: int,
    body: RefundIn,
    db: DB,
    admin: Admin,
    provider: ProviderDep,
    clock: ClockDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Refund part or all of the order's payment. Requires an Idempotency-Key: a retry with the
    same key returns the same refund (header Idempotent-Replayed: true on a replay) and never
    refunds twice. A full refund moves the order to refunded and revokes its license keys."""
    result = refund_service.create_refund(
        db,
        provider,
        admin,
        order_id=order_id,
        amount_cents=body.amount_cents,
        reason=body.reason,
        idempotency_key=idempotency_key,
        now=clock.now(),
    )
    content = RefundOut.model_validate(result.body).model_dump(mode="json")
    headers = {"Idempotent-Replayed": "true"} if result.replayed else None
    return JSONResponse(content, status_code=result.status_code, headers=headers)


@router.get(
    "/{order_id}/refunds",
    operation_id="listOrderRefunds",
    response_model=OrderRefundsOut,
    responses=ERRORS,
)
def list_refunds(order_id: int, db: DB) -> OrderRefundsOut:
    """Every refund of the order, oldest first, with what is left to refund."""
    r = refund_service.list_refunds(db, order_id)
    return OrderRefundsOut(
        order_id=r.order.id,
        order_number=r.order.number,
        order_status=r.order.status,
        currency=r.payment.currency if r.payment else r.order.currency,
        paid_cents=r.payment.amount_cents if r.payment else 0,
        refunded_cents=r.refunded_cents,
        pending_cents=r.pending_cents,
        remaining_cents=r.remaining_cents,
        items=[RefundOut.model_validate(refund_service.refund_body(db, x)) for x in r.refunds],
    )
