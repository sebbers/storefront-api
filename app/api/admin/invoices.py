"""Admin: usage invoices (list, detail) and the invoice run for a period."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.domain.tiers import TierError, parse_period
from app.errors import AppError
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.payments import ProviderDep
from app.repositories.usage import InvoiceSummary
from app.schemas.common import ErrorResponse, Page
from app.schemas.usage import (
    InvoiceDetailOut,
    InvoiceLineOut,
    InvoiceOrderOut,
    InvoicePaymentOut,
    InvoiceRunIn,
    InvoiceRunOut,
    InvoiceStatus,
    InvoiceSummaryOut,
    TierChargeOut,
)
from app.services import invoicing as service

router = APIRouter(prefix="/admin/invoices", tags=["admin", "usage"], dependencies=[Depends(require_admin)])

_ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}


def _summary_fields(s: InvoiceSummary) -> dict[str, Any]:
    i = s.invoice
    return {
        "id": i.id,
        "user_id": i.user_id,
        "user_email": s.user_email,
        "period_start": i.period_start,
        "period_end": i.period_end,
        "status": i.status,
        "subtotal_cents": i.subtotal_cents,
        "tax_cents": s.tax_cents,
        "total_cents": s.total_cents,
        "currency": s.currency,
        "order_number": s.order_number,
        "finalized_at": i.finalized_at,
        "created_at": i.created_at,
    }


def _after_id(cursor: str | None) -> int | None:
    values = decode_cursor(cursor)
    if values is None:
        return None
    try:
        return int(values[0])
    except (ValueError, TypeError, IndexError) as exc:
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after") from exc


@router.post(
    "/run",
    operation_id="adminRunInvoices",
    response_model=InvoiceRunOut,
    responses={**_ERRORS, 422: {"model": ErrorResponse, "description": "period_not_over or a malformed period"}},
)
def run_invoices(body: InvoiceRunIn, db: DB, admin: Admin, provider: ProviderDep, clock: ClockDep) -> InvoiceRunOut:
    """Invoice and charge every customer with unbilled usage up to the end of `period`
    (YYYY-MM, a month that is over). Idempotent: running it again bills and charges nothing
    twice; it only picks up what an earlier run left (no card then, a crash, a provider error)."""
    try:
        period = parse_period(body.period)
    except TierError as exc:
        raise AppError(exc.code, exc.message, field="period", status=422) from exc
    s = service.run_for_admin(db, provider, period=period, now=clock.now(), actor_id=actor_id(admin))
    return InvoiceRunOut(
        period=str(s.period),
        period_start=s.period.start,
        period_end=s.period.end,
        customers=s.customers,
        invoices_created=s.invoices_created,
        invoices_existing=s.invoices_existing,
        zero_amount=s.zero_amount,
        carried_forward=s.carried_forward,
        charged=s.charged,
        payment_failed=s.payment_failed,
        processing=s.processing,
        errors=s.errors,
    )


@router.get("", operation_id="adminListInvoices", response_model=Page[InvoiceSummaryOut], responses=_ERRORS)
def list_invoices(
    db: DB,
    status: Annotated[InvoiceStatus | None, Query()] = None,
    user_id: Annotated[int | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[InvoiceSummaryOut]:
    """Newest first."""
    rows, next_id = service.list_invoices(
        db, status=status, user_id=user_id, after_id=_after_id(after), limit=clamp_limit(limit)
    )
    return Page[InvoiceSummaryOut](
        items=[InvoiceSummaryOut(**_summary_fields(r)) for r in rows],
        next_cursor=encode_cursor(next_id) if next_id is not None else None,
    )


@router.get(
    "/{invoice_id}",
    operation_id="adminGetInvoice",
    response_model=InvoiceDetailOut,
    responses={**_ERRORS, 404: {"model": ErrorResponse}},
)
def get_invoice(invoice_id: int, db: DB) -> InvoiceDetailOut:
    """Lines with their tier breakdown, how many events the invoice bills, and its order."""
    d = service.invoice_detail(db, invoice_id)
    o = d.order
    return InvoiceDetailOut(
        **_summary_fields(d.summary),
        events_count=d.events_count,
        lines=[
            InvoiceLineOut(
                id=ln.id,
                meter_id=ln.meter_id,
                meter_key=ln.meter_key,
                meter_name=ln.meter_name,
                unit=ln.unit,
                quantity=ln.quantity,
                amount_cents=ln.amount_cents,
                events_count=ln.events_count,
                tier_detail=[TierChargeOut.model_validate(t) for t in ln.tier_detail],
            )
            for ln in d.lines
        ],
        order=None
        if o is None
        else InvoiceOrderOut(
            number=o.number,
            status=o.status,
            subtotal_cents=o.subtotal_cents,
            tax_cents=o.tax_cents,
            total_cents=o.total_cents,
            currency=o.currency,
            paid_at=o.paid_at,
            payments=[
                InvoicePaymentOut(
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
        ),
    )
