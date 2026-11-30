"""The customer's usage invoices: list them, and pay an open (or uncollectible) one now."""

from typing import Annotated, Any

from fastapi import APIRouter, Header, Query

from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.domain.tiers import period_containing
from app.errors import AppError
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.payments import ProviderDep
from app.schemas.common import ErrorResponse, Page
from app.schemas.subscriptions import PaymentActionOut
from app.schemas.usage import AccountInvoiceOut, PayInvoiceOut
from app.services import invoicing as service

router = APIRouter(prefix="/account/invoices", tags=["account", "usage"])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}}


def _out(inv: service.AccountInvoice) -> AccountInvoiceOut:
    s = inv.summary
    a = inv.action
    return AccountInvoiceOut(
        id=s.invoice.id,
        period=str(period_containing(s.invoice.period_start)),
        period_start=s.invoice.period_start,
        period_end=s.invoice.period_end,
        status=s.invoice.status,
        subtotal_cents=s.invoice.subtotal_cents,
        tax_cents=s.tax_cents,
        total_cents=s.total_cents,
        currency=s.currency,
        order_number=s.order_number,
        finalized_at=s.invoice.finalized_at,
        next_retry_at=inv.next_retry_at,
        payable=s.invoice.status in service.PAYABLE and s.order_status in ("pending", "failed"),
        payment_action=(
            PaymentActionOut(
                client_secret=a.client_secret,
                order_number=a.order_number,
                amount_cents=a.amount_cents,
                currency=a.currency,
            )
            if a is not None
            else None
        ),
    )


def _after(cursor: str | None) -> int | None:
    values = decode_cursor(cursor)
    if values is None:
        return None
    try:
        (invoice_id,) = values
        return int(invoice_id)
    except (ValueError, TypeError) as exc:
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after") from exc


@router.get("", operation_id="listAccountInvoices", response_model=Page[AccountInvoiceOut], responses=ERRORS)
def list_invoices(
    db: DB,
    user: User,
    after: Annotated[str | None, Query()] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AccountInvoiceOut]:
    """Newest first. `payment_action` is set when the last charge needs 3D Secure: pass its
    `client_secret` to stripe.confirmCardPayment; the webhook then pays the invoice. Pass
    `next_cursor` back as `after` for the next page."""
    n = clamp_limit(limit, default=20)
    rows, next_id = service.account_invoices(db, user.id, after_id=_after(after), limit=n)
    return Page[AccountInvoiceOut](
        items=[_out(r) for r in rows], next_cursor=encode_cursor(next_id) if next_id is not None else None
    )


@router.post(
    "/{invoice_id}/pay",
    operation_id="payAccountInvoice",
    response_model=PayInvoiceOut,
    responses={
        **ERRORS,
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        502: {"model": ErrorResponse},
    },
)
def pay_invoice(
    invoice_id: int,
    db: DB,
    user: User,
    provider: ProviderDep,
    clock: ClockDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PayInvoiceOut:
    """Charge the default saved card for an open (or uncollectible) invoice now. Requires an
    Idempotency-Key: the same key always means the same attempt, so a retried request never
    charges twice. A declined card is a 200 with outcome `payment_failed`; `requires_action`
    means confirm `invoice.payment_action.client_secret` in the browser. 409
    `invoice_not_payable` (already paid), `no_payment_method`, `payment_in_progress`."""
    result = service.pay_invoice(db, provider, user.id, invoice_id, idempotency_key=idempotency_key, now=clock.now())
    return PayInvoiceOut(
        outcome=result.outcome,
        failure_code=result.failure_code,
        failure_message=result.failure_message,
        invoice=_out(result.invoice),
    )
