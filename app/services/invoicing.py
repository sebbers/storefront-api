"""The monthly usage invoice run (docs/decisions/0005-usage-billing.md).

`run(period)` bills every customer with unbilled usage up to the end of a calendar month
that is over. It is idempotent: running it twice, or two runs at once, creates one invoice
per customer per period and charges it once. Per customer:

1. ONE transaction (`build_invoice`): INSERT the invoice ON CONFLICT (user_id, period_start,
   period_end) DO NOTHING and lock it. If it already existed and was finalized, stop: a run
   already billed this customer for the period. Otherwise attach the unbilled events
   (`UPDATE usage_events SET invoice_id ... WHERE invoice_id IS NULL AND occurred_at <
   period_end`: the period's events plus late or carried-forward ones from earlier months),
   aggregate them per meter AND calendar month, price each month with the meter's tiers on
   its own (a late event after what its month already billed), and insert one invoice_line
   per meter: the sum of its months, with each month's tier breakdown. A zero subtotal
   finalizes the invoice as paid with no charge.
   Otherwise create an order (kind 'invoice', one 'usage' item per line, tax from the
   customer's latest billing address), link it, mark the invoice open. COMMIT.
2. Outside any transaction (`charge_invoice`): charge the default saved card off-session
   with idempotency key "order:<order_id>:charge". The key comes from our own row, so a
   retry after a crash between the charge and step 3 gets the same charge back instead of
   a second one.
3. ONE transaction: record the payment. Success: payments row, "payment.succeeded",
   fulfilment.mark_order_paid (which emits "order.paid"; the subscriber in
   app/handlers/usage.py marks the invoice paid). Failure, or no saved card: the invoice
   stays open, the order is failed, and the customer gets an invoice_payment_failed email.

Step 2 runs for every open invoice of the period whose order has no payment attempt yet, so
a rerun picks up invoices a crashed run built but never charged, or charged but never
recorded. An invoice whose charge failed has a payment row and is not charged again by a
run (no retry schedule for invoices yet: see open questions in the decision record).

The provider is never called while a transaction holds row locks.

One customer's failure (bad data, a tax error, an unexpected exception) is logged and counted
in `errors` and never stops the run for the customers after them.
"""

from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Literal

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.db import get_engine
from app.domain import order_state
from app.domain.lines import PricedLine
from app.domain.money import Money
from app.domain.pricing import price_lines
from app.domain.tiers import Period, period_containing
from app.emails import enqueue_email
from app.errors import AppError, NotFound
from app.events import emit
from app.jobs.queue import enqueue
from app.payments.provider import ChargeResult, PaymentProvider, ProviderError
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.repositories import usage as repo
from app.repositories.orders import Order
from app.repositories.usage import Invoice
from app.schemas.common import Address
from app.services import fulfilment, tax
from app.services.usage import CURRENCY, months_with_billed, price_meter

log = structlog.get_logger()

# The smallest amount the card networks accept (USD). A total between 1 cent and this can't be
# charged; the customer's events stay unbilled and roll into the next period's invoice.
MINIMUM_CHARGE_CENTS = 50

BuildOutcome = Literal["created", "existing", "zero_amount", "carried_forward"]
ChargeOutcome = Literal["charged", "payment_failed", "processing", "skipped", "error"]


@dataclass
class RunSummary:
    period: Period
    customers: int = 0
    invoices_created: int = 0
    invoices_existing: int = 0
    zero_amount: int = 0
    carried_forward: int = 0
    charged: int = 0
    payment_failed: int = 0
    processing: int = 0
    errors: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {f.name: str(self.period) if f.name == "period" else getattr(self, f.name) for f in fields(self)}


def ensure_period_over(period: Period, *, now: datetime) -> None:
    if period.end > now:
        raise AppError(
            "period_not_over",
            f"{period} isn't over yet: a period can be invoiced from {period.end.isoformat()}",
            field="period",
            status=422,
        )


def run(session: Session, provider: PaymentProvider, *, period: Period, now: datetime) -> RunSummary:
    """Invoice and charge every customer with unbilled usage up to the end of `period`."""
    ensure_period_over(period, now=now)
    summary = RunSummary(period)
    user_ids = repo.users_with_unbilled_events(session, before=period.end)
    session.commit()
    summary.customers = len(user_ids)
    for user_id in user_ids:
        try:
            built = build_invoice(session, user_id, period=period, now=now)
        except Exception:
            # build_invoice rolled its transaction back: nothing of this customer's is
            # billed or attached, and the next run tries them again.
            session.rollback()
            summary.errors += 1
            log.exception("invoice.build_failed", user_id=user_id, period=str(period))
            continue
        if built == "created":
            summary.invoices_created += 1
        elif built == "existing":
            summary.invoices_existing += 1
        elif built == "zero_amount":
            summary.zero_amount += 1
        else:
            summary.carried_forward += 1

    to_charge = repo.invoices_awaiting_charge(session, period_start=period.start, period_end=period.end)
    session.commit()
    for invoice_id in to_charge:
        try:
            charged = charge_invoice(session, provider, invoice_id, now=now)
        except Exception:
            # Not a provider error (those return "error"): a bug or bad data while recording.
            # Whatever was written is rolled back; the invoice has no payment row, so the next
            # run replays the same idempotency key and records the charge then.
            session.rollback()
            summary.errors += 1
            log.exception("invoice.charge_failed", invoice_id=invoice_id, period=str(period))
            continue
        if charged == "charged":
            summary.charged += 1
        elif charged == "payment_failed":
            summary.payment_failed += 1
        elif charged == "processing":
            summary.processing += 1
        elif charged == "error":
            summary.errors += 1
    log.info("invoice_run.finished", **summary.as_dict())
    return summary


# ---------------------------------------------------------------- step 1: the invoice


def _line_name(product_name: str, meter_name: str, quantity: int, unit: str) -> str:
    return f"{product_name}: {meter_name} ({quantity} {unit})"


def build_invoice(session: Session, user_id: int, *, period: Period, now: datetime) -> BuildOutcome:
    """One customer's invoice for the period, in one transaction (commits or rolls back)."""
    try:
        repo.lock_user_billing(session, user_id)
        invoice, created = repo.lock_or_create_invoice(
            session, user_id, period_start=period.start, period_end=period.end
        )
        if not created and invoice.status != "draft":
            # Billed by an earlier (or concurrent) run. Events that arrived since are late:
            # they stay unbilled and go on the next period's invoice.
            session.commit()
            return "existing"

        claimed = repo.claim_events(session, invoice.id, user_id, before=period.end)
        usage = months_with_billed(session, user_id, claimed, exclude_invoice_id=invoice.id)
        meters = repo.meters_by_id(session, sorted(usage))

        lines: list[PricedLine] = []
        subtotal = 0
        for meter_id in sorted(usage):
            meter = meters[meter_id]
            charge = price_meter(meter, usage[meter_id])
            repo.insert_line(
                session,
                invoice.id,
                meter_id=meter.id,
                quantity=charge.quantity,
                amount_cents=charge.amount_cents,
                tier_detail=charge.detail_json(),
            )
            subtotal += charge.amount_cents
            lines.append(
                PricedLine(
                    price_id=0,  # usage has no price row; order_items.price_id stays NULL
                    product_id=meter.product_id,
                    product_name=_line_name(meter.product_name, meter.name, charge.quantity, meter.unit),
                    price_kind="usage",
                    unit_amount_cents=charge.amount_cents,
                    quantity=1,
                )
            )

        if subtotal == 0:
            repo.finalize_invoice(session, invoice.id, status="paid", subtotal_cents=0, order_id=None, now=now)
            _audit_invoice(session, invoice, status="paid", subtotal=0, order=None, lines=len(lines))
            session.commit()
            log.info("invoice.zero_amount", invoice_id=invoice.id, user_id=user_id, period=str(period))
            return "zero_amount"

        address_json = repo.latest_billing_address(session, user_id)
        address = Address.model_validate(address_json) if address_json else None
        tax_result = tax.quote_tax(session, lines=lines, line_discounts=[0] * len(lines), address=address, now=now)
        totals = price_lines(lines, None, tax_result, currency=CURRENCY)
        if totals.total_cents < MINIMUM_CHARGE_CENTS:
            session.rollback()  # no invoice; the events stay unbilled for the next period
            log.info("invoice.carried_forward", user_id=user_id, period=str(period), total_cents=totals.total_cents)
            return "carried_forward"

        order = orders_repo.insert_order(
            session,
            user_id=user_id,
            kind="invoice",
            totals=totals,
            cart_id=None,
            discount_id=None,
            billing_address=address.model_dump() if address is not None else None,
            tax_detail={"jurisdiction": tax_result.jurisdiction, **tax_result.detail}
            if tax_result.jurisdiction or tax_result.detail
            else None,
        )
        for line in totals.lines:
            repo.insert_usage_item(
                session,
                order.id,
                product_id=line.product_id,
                product_name=line.product_name,
                amount_cents=line.unit_amount_cents,
                tax_cents=line.tax_cents,
                tax_rate_bps=line.tax_rate_bps,
                tax_jurisdiction=tax_result.jurisdiction,
            )
        repo.finalize_invoice(session, invoice.id, status="open", subtotal_cents=subtotal, order_id=order.id, now=now)
        _audit_invoice(session, invoice, status="open", subtotal=subtotal, order=order, lines=len(lines))
        session.commit()
        log.info("invoice.finalized", invoice_id=invoice.id, order_id=order.id, total_cents=order.total_cents)
        return "created"
    except BaseException:
        session.rollback()
        raise


def _audit_invoice(
    session: Session, invoice: Invoice, *, status: str, subtotal: int, order: Order | None, lines: int
) -> None:
    audit.record(
        session,
        action="invoice.finalized",
        entity_type="invoice",
        entity_id=invoice.id,
        before={"status": invoice.status},
        after={
            "status": status,
            "user_id": invoice.user_id,
            "period_start": invoice.period_start,
            "period_end": invoice.period_end,
            "subtotal_cents": subtotal,
            "lines": lines,
            "order_id": order.id if order else None,
            "total_cents": order.total_cents if order else 0,
        },
    )


# ---------------------------------------------------------------- steps 2 and 3: the charge


def charge_key(order_id: int) -> str:
    return f"order:{order_id}:charge"


def charge_invoice(session: Session, provider: PaymentProvider, invoice_id: int, *, now: datetime) -> ChargeOutcome:
    """Charge an open invoice's order with the customer's default card and record the result."""
    with get_engine().connect() as lock_conn:
        if not repo.try_charge_lock(lock_conn, invoice_id):
            return "skipped"  # another runner is charging it right now
        try:
            return _charge_locked(session, provider, invoice_id, now=now)
        finally:
            repo.release_charge_lock(lock_conn, invoice_id)


def _charge_locked(session: Session, provider: PaymentProvider, invoice_id: int, *, now: datetime) -> ChargeOutcome:
    invoice = repo.get_invoice(session, invoice_id)
    order = orders_repo.get(session, invoice.order_id) if invoice and invoice.order_id else None
    if invoice is None or order is None or invoice.status != "open" or order.status not in ("pending", "failed"):
        session.commit()
        return "skipped"
    if payments_repo.for_order(session, order.id):
        session.commit()
        return "skipped"  # attempted already (a concurrent runner finished first)
    contact = orders_repo.contact(session, order.user_id)
    payment_method = repo.default_payment_method(session, order.user_id, provider=provider.name)
    session.commit()  # end the read snapshot before calling out

    if payment_method is None:
        try:
            locked = orders_repo.lock(session, order.id)
            assert locked is not None
            audit.record(
                session,
                action="invoice.charge",
                entity_type="invoice",
                entity_id=invoice.id,
                after={"order_id": locked.id, "status": "failed", "failure_code": "no_payment_method"},
            )
            _mark_failed(session, invoice, locked, code="no_payment_method", message="No saved card to charge", now=now)
            session.commit()
        except BaseException:
            session.rollback()
            raise
        return "payment_failed"

    try:
        customer_id = contact.stripe_customer_id
        if not customer_id:
            created = provider.create_customer(
                email=contact.email, name=contact.name, idempotency_key=f"customer:{order.user_id}"
            )
            customer_id = payments_repo.set_customer_id(session, order.user_id, created)
            session.commit()
        result = provider.charge_off_session(
            amount_cents=order.total_cents,
            currency=order.currency,
            customer_id=customer_id,
            payment_method_id=payment_method,
            idempotency_key=charge_key(order.id),
            metadata={"order_id": str(order.id), "order_number": order.number, "invoice_id": str(invoice.id)},
        )
    except ProviderError as exc:
        # Unknown whether money moved. Record nothing: the next run replays the same
        # idempotency key and learns the outcome.
        session.rollback()
        log.warning("invoice.charge_error", invoice_id=invoice.id, order_id=order.id, code=exc.code)
        return "error"
    return record_charge(session, provider, invoice, order, result, now=now)


def record_charge(
    session: Session, provider: PaymentProvider, invoice: Invoice, order: Order, result: ChargeResult, *, now: datetime
) -> ChargeOutcome:
    """Step 3, in one transaction. Idempotent: the payments row is unique per provider id, and
    an order a webhook already marked paid is left alone."""
    try:
        locked = orders_repo.lock(session, order.id)
        assert locked is not None
        payment = payments_repo.insert(
            session,
            order_id=locked.id,
            provider=provider.name,
            provider_payment_id=result.id,
            amount_cents=locked.total_cents,
            currency=locked.currency,
            status=result.status,
        )
        if result.failure_code or result.failure_message:
            payments_repo.set_status(
                session,
                payment.id,
                result.status,
                now=now,
                failure_code=result.failure_code,
                failure_message=result.failure_message,
            )
        audit.record(
            session,
            action="invoice.charge",
            entity_type="invoice",
            entity_id=invoice.id,
            after={
                "order_id": locked.id,
                "payment_id": payment.id,
                "status": result.status,
                "amount_cents": locked.total_cents,
                "failure_code": result.failure_code,
            },
        )
        if result.status == "succeeded":
            if not order_state.is_paid(locked.status):  # type: ignore[arg-type]
                emit(session, "payment.succeeded", payment_id=payment.id, order_id=locked.id)
                fulfilment.mark_order_paid(session, locked, now=now, payment_id=payment.id)
            session.commit()
            log.info("invoice.charged", invoice_id=invoice.id, order_id=locked.id, payment_id=payment.id)
            return "charged"
        if result.status == "processing":
            session.commit()  # the provider's webhook finishes it
            return "processing"
        _mark_failed(
            session,
            invoice,
            locked,
            code=result.failure_code or result.status,
            message=result.failure_message or "The payment didn't go through",
            now=now,
        )
        session.commit()
        return "payment_failed"
    except BaseException:
        session.rollback()
        raise


def _mark_failed(session: Session, invoice: Invoice, order: Order, *, code: str, message: str, now: datetime) -> None:
    """In the caller's transaction, with the order locked: the invoice stays open (still
    owed), the order is failed, and the customer is emailed (once per invoice and reason)."""
    if order.status == "pending":
        orders_repo.set_status(
            session, order.id, order_state.next_status("pending", "payment_failed"), paid_at=None, now=now
        )
    contact = orders_repo.contact(session, order.user_id)
    app_url = get_settings().app_url
    enqueue_email(
        session,
        to=contact.email,
        template="invoice_payment_failed",
        context={
            "customer_name": contact.name,
            "period": str(period_containing(invoice.period_start)),
            "order_number": order.number,
            "total": str(Money(order.total_cents, order.currency)),
            "reason_code": code,
            "reason": message,
            "payment_methods_url": f"{app_url}/account/payment-methods",
            "order_url": f"{app_url}/account/orders/{order.number}",
        },
        dedupe_key=f"invoice_payment_failed:{invoice.id}:{code}",
    )
    log.warning("invoice.payment_failed", invoice_id=invoice.id, order_id=order.id, code=code)


# ---------------------------------------------------------------- order.paid -> invoice paid


def on_order_paid(session: Session, order_id: int) -> bool:
    """Mark the order's invoice paid, whichever path paid it (this run, or the provider's
    webhook for an off-session charge that needed the customer). In the caller's transaction."""
    invoice = repo.invoice_for_order(session, order_id)
    if invoice is None:
        return False
    if not repo.set_invoice_status(session, invoice.id, "paid", only_from=("open", "draft")):
        return False
    audit.record(
        session,
        action="invoice.paid",
        entity_type="invoice",
        entity_id=invoice.id,
        before={"status": invoice.status},
        after={"status": "paid", "order_id": order_id},
    )
    log.info("invoice.paid", invoice_id=invoice.id, order_id=order_id)
    _invoice_receipt(session, invoice, order_id)
    return True


def _invoice_receipt(session: Session, invoice: Invoice, order_id: int) -> None:
    """fulfilment.mark_order_paid sends no receipt for invoice orders (its SENDS_RECEIPT), so
    the invoice's receipt goes out here, deduped on fulfilment's key "receipt:<order id>"."""
    order = orders_repo.get(session, order_id)
    if order is None:
        return
    contact = orders_repo.contact(session, invoice.user_id)
    enqueue_email(
        session,
        to=contact.email,
        template="invoice_receipt",
        context={
            "customer_name": contact.name,
            "period": str(period_containing(invoice.period_start)),
            "order_number": order.number,
            "total": str(Money(order.total_cents, order.currency)),
            "order_url": f"{get_settings().app_url}/account/orders/{order.number}",
        },
        dedupe_key=f"receipt:{order_id}",
    )


# ---------------------------------------------------------------- scheduling


def schedule_previous_month(session: Session, *, now: datetime) -> int | None:
    """Enqueue the run for the month before `now` (always over). The dedupe key makes the
    hourly scheduler enqueue it once per month however often it fires."""
    period = period_containing(now).previous()
    return enqueue(session, "invoice_run", {"period": str(period)}, dedupe_key=f"invoice-run:{period}")


# ---------------------------------------------------------------- admin


def run_for_admin(
    session: Session, provider: PaymentProvider, *, period: Period, now: datetime, actor_id: int | None
) -> RunSummary:
    """POST /admin/invoices/run: the same idempotent run, plus an audit row for who asked."""
    ensure_period_over(period, now=now)
    summary = run(session, provider, period=period, now=now)
    audit.record(
        session,
        action="invoice.run",
        entity_type="invoice_run",
        entity_id=None,
        actor_id=actor_id,
        after=summary.as_dict(),
    )
    session.commit()
    return summary


def list_invoices(
    session: Session, *, status: str | None, user_id: int | None, after_id: int | None, limit: int
) -> tuple[list[repo.InvoiceSummary], int | None]:
    rows = repo.list_invoices(session, status=status, user_id=user_id, after_id=after_id, limit=limit + 1)
    return rows[:limit], (rows[limit - 1].invoice.id if len(rows) > limit else None)


@dataclass(frozen=True)
class InvoiceDetail:
    summary: repo.InvoiceSummary
    lines: list[repo.InvoiceLine]
    events_count: int
    order: Order | None
    payments: list[payments_repo.Payment]


def invoice_detail(session: Session, invoice_id: int) -> InvoiceDetail:
    summary = repo.invoice_summary(session, invoice_id)
    if summary is None:
        raise NotFound("invoice")
    order_id = summary.invoice.order_id
    order = orders_repo.get(session, order_id) if order_id is not None else None
    lines = repo.invoice_lines(session, invoice_id)
    return InvoiceDetail(
        summary=summary,
        lines=lines,
        events_count=sum(line.events_count for line in lines),
        order=order,
        payments=payments_repo.for_order(session, order_id) if order_id is not None else [],
    )
