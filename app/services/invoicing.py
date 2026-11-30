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
2. Outside any transaction (`charge_invoice`): commit a `charge_attempts` row (card, amount),
   then charge the default saved card off-session with idempotency key
   "order:<order_id>:attempt:<attempt id>" and metadata naming the order and the attempt. A
   crash between the charge and step 3 leaves the attempt unrecorded: the next run (or retry,
   or pay request) replays exactly that request and gets the same charge back instead of a
   second one, even if the customer's default card changed meanwhile; the charge's webhook
   is matched by its metadata.
3. ONE transaction: record the payment. Success: payments row, "payment.succeeded",
   fulfilment.mark_order_paid (which emits "order.paid"; the subscriber in
   app/handlers/usage.py marks the invoice paid). Failure, or no saved card: the invoice
   stays open, the order is failed, and the customer gets an invoice_payment_failed email
   saying when the next try is. 3D Secure (requires_action): the same, and the payment keeps
   its client_secret for GET /account/invoices (the webhook pays it once confirmed).

Step 2 runs for every open invoice of the period whose order has no payment attempt yet, so
a rerun picks up invoices a crashed run built but never charged, or charged but never
recorded. After a failure the invoice is retried automatically (`schedule_retries`, the
`invoice_retry` job) 1, 3 and 5 days after the first failure, with an email each time, and
then marked uncollectible. Before any new attempt, an earlier intent that is still open is
looked up at the provider (succeeded: recorded, nothing charged; an abandoned 3DS intent is
canceled first). The customer can also pay an open or uncollectible invoice at any time
(POST /account/invoices/{id}/pay), one attempt per Idempotency-Key.

The provider is never called while a transaction holds row locks.

One customer's failure (bad data, a tax error, an unexpected exception) is logged and counted
in `errors` and never stops the run for the customers after them.
"""

from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Literal

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.db import get_engine
from app.domain import order_state, payment_state
from app.domain.billing_periods import next_retry_at
from app.domain.lines import PricedLine
from app.domain.money import Money
from app.domain.payment_state import PaymentStatus
from app.domain.pricing import price_lines
from app.domain.tiers import Period, period_containing
from app.emails import enqueue_email
from app.errors import AppError, Conflict, NotFound
from app.events import emit
from app.jobs.queue import enqueue, status_by_dedupe_key
from app.payments.provider import (
    ChargeResult,
    IntentLookup,
    PaymentProvider,
    ProviderError,
    charge_attempt_key,
    charge_metadata,
    find_attempt_intent,
    lookup_intent,
)
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.repositories import usage as repo
from app.repositories.orders import Order
from app.repositories.usage import Invoice
from app.schemas.common import Address
from app.services import fulfilment, idempotency, tax, webhooks
from app.services.usage import CURRENCY, months_with_billed, price_meter

log = structlog.get_logger()

# The smallest amount the card networks accept (USD). A total between 1 cent and this can't be
# charged; the customer's events stay unbilled and roll into the next period's invoice.
MINIMUM_CHARGE_CENTS = 50

BuildOutcome = Literal["created", "existing", "zero_amount", "carried_forward"]
# "busy": another runner holds this invoice's charge lock right now (try again shortly);
# "skipped": nothing to do (paid, not payable, a stale retry job).
ChargeOutcome = Literal["charged", "payment_failed", "requires_action", "processing", "skipped", "busy", "error"]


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
        elif charged in ("payment_failed", "requires_action"):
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

ChargeMode = Literal["run", "retry", "pay"]
OPEN_STATUSES = frozenset({"requires_action", "processing"})
# Stripe keeps an idempotency key for 24 hours; replay well inside that.
REPLAY_WINDOW = timedelta(hours=23)
RETRY_BATCH = 200


def charge_invoice(
    session: Session,
    provider: PaymentProvider,
    invoice_id: int,
    *,
    now: datetime,
    mode: ChargeMode = "run",
    retry_count: int | None = None,
    request_key: str | None = None,
) -> ChargeOutcome:
    """Charge an invoice's order with the customer's default card and record the result.

    mode "run": the invoice run's first charge (skipped once any attempt was recorded).
    mode "retry": the automatic retry `retry_count + 1` of an open invoice (pinned: a stale
    job changes nothing). mode "pay": the customer's POST /account/invoices/{id}/pay, one
    attempt per `request_key` (their Idempotency-Key): a repeated request replays or returns
    that attempt instead of charging again."""
    with get_engine().connect() as lock_conn:
        if not repo.try_charge_lock(lock_conn, invoice_id):
            return "busy"  # another runner is charging it right now
        try:
            return _charge_locked(
                session, provider, invoice_id, now=now, mode=mode, retry_count=retry_count, request_key=request_key
            )
        finally:
            repo.release_charge_lock(lock_conn, invoice_id)


@dataclass(frozen=True)
class _Plan:
    invoice: Invoice
    order: Order
    attempt: payments_repo.ChargeAttempt
    # An attempt an earlier run committed and never recorded (vs one made in this run).
    replay: bool = False


def _charge_locked(
    session: Session,
    provider: PaymentProvider,
    invoice_id: int,
    *,
    now: datetime,
    mode: ChargeMode,
    retry_count: int | None,
    request_key: str | None,
) -> ChargeOutcome:
    for _ in range(4):
        plan = _prepare_charge(
            session, provider, invoice_id, now=now, mode=mode, retry_count=retry_count, request_key=request_key
        )
        if plan == "verified":
            continue  # earlier attempts were settled: decide again from the current state
        if isinstance(plan, str):
            return plan
        charged = _charge_plan(session, provider, plan, now=now, mode=mode)
        if charged == "verified":
            continue  # a replay the provider refused was abandoned: a fresh attempt follows
        return charged
    log.error("invoice.too_many_passes", invoice_id=invoice_id)
    return "skipped"


def _prepare_charge(
    session: Session,
    provider: PaymentProvider,
    invoice_id: int,
    *,
    now: datetime,
    mode: ChargeMode,
    retry_count: int | None,
    request_key: str | None,
) -> "_Plan | ChargeOutcome | Literal['verified']":
    """Decide what to charge, in one transaction that ends before any provider call."""
    invoice = repo.get_invoice(session, invoice_id)
    order = orders_repo.get(session, invoice.order_id) if invoice and invoice.order_id else None
    payable = ("open", "uncollectible") if mode == "pay" else ("open",)
    if invoice is None or order is None or invoice.status not in payable or order.status not in ("pending", "failed"):
        session.commit()
        return "skipped"
    collection = orders_repo.invoice_collections(session, [invoice.id])[invoice.id]
    if mode == "retry" and (
        retry_count != collection.retry_count or collection.next_retry_at is None or collection.next_retry_at > now
    ):
        session.commit()
        return "skipped"  # a stale retry job: another attempt moved the schedule on
    existing = payments_repo.for_order(session, order.id)
    if any(p.status == "succeeded" for p in existing):
        session.commit()
        return "skipped"  # paid; order.paid marks the invoice
    if request_key is not None:
        prior = payments_repo.attempt_for_request(session, order.id, request_key)
        if prior is not None and prior.provider_payment_id is not None:
            # The same pay request again: answer with what that attempt did.
            payment = payments_repo.find_by_provider_id(session, prior.provider, prior.provider_payment_id)
            session.commit()
            return _outcome_of(payment.status if payment is not None else "failed")
        if prior is not None and prior.abandoned_at is not None:
            session.commit()
            return "payment_failed"  # the provider refused that request: a new key tries again
        if prior is not None:
            session.commit()
            if now - prior.created_at > REPLAY_WINDOW:
                return _resolve_unrecorded(session, provider, invoice, order, prior, now=now, mode=mode)
            return _Plan(invoice, order, prior, replay=True)
    previous = payments_repo.latest_attempt(session, order.id)
    if previous is not None and previous.unrecorded:
        # A worker charged (or was about to) and died before recording: replay that exact
        # request (same key, card and amount) to learn its outcome, never a new charge first.
        session.commit()
        if now - previous.created_at > REPLAY_WINDOW:
            # The provider forgets idempotency keys after a day, so a replay now could charge
            # again: look the attempt up by its metadata instead.
            return _resolve_unrecorded(session, provider, invoice, order, previous, now=now, mode=mode)
        return _Plan(invoice, order, previous, replay=True)
    if mode == "run" and any(p.status != "canceled" for p in existing):
        session.commit()
        return "skipped"  # attempted already (a concurrent runner finished first)
    open_payments = [p for p in existing if p.status in OPEN_STATUSES]
    if open_payments:
        session.commit()
        return _verify_open_intents(session, provider, invoice, order, open_payments, now=now, mode=mode)

    payment_method = repo.default_payment_method(session, order.user_id, provider=provider.name)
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
            _mark_failed(
                session,
                invoice,
                locked,
                code="no_payment_method",
                message="No saved card to charge",
                now=now,
                mode=mode,
            )
            session.commit()
        except BaseException:
            session.rollback()
            raise
        return "payment_failed"
    attempt = payments_repo.insert_attempt(
        session,
        order_id=order.id,
        attempt=collection.retry_count + (1 if mode == "retry" else 0),
        provider=provider.name,
        provider_payment_method_id=payment_method,
        amount_cents=order.total_cents,
        currency=order.currency,
        now=now,
        request_key=request_key,
    )
    session.commit()
    return _Plan(invoice, order, attempt)


def _outcome_of(status: str) -> ChargeOutcome:
    if status == "succeeded":
        return "charged"
    if status == "processing":
        return "processing"
    if status == "requires_action":
        return "requires_action"
    return "payment_failed"


def _verify_open_intents(
    session: Session,
    provider: PaymentProvider,
    invoice: Invoice,
    order: Order,
    open_payments: list[payments_repo.Payment],
    *,
    now: datetime,
    mode: ChargeMode,
) -> "ChargeOutcome | Literal['verified']":
    """An earlier attempt is still open (3DS pending, a debit settling): ask the provider
    before charging again. Succeeded: record it (paid, nothing charged). Processing: wait for
    its webhook. Anything else not final (requires_action, or the requires_payment_method
    Stripe leaves an off-session 3DS decline in): abandoned, so `lookup_intent` cancels it
    first (it could otherwise still be paid on top of the new charge). A `processing` payment
    whose debit failed at the provider (its webhook not here yet) is recorded as the webhook
    would, failure bookkeeping included, and nothing else is charged in this run, unless it
    is the customer's pay request. No transaction is open while calling out."""
    statuses: list[tuple[payments_repo.Payment, IntentLookup]] = []
    for payment in open_payments:
        found = lookup_intent(provider, payment.provider_payment_id)
        log.info(
            "invoice.open_intent_looked_up",
            invoice_id=invoice.id,
            payment_id=payment.id,
            reported=found.reported,
            status=found.status,
        )
        statuses.append((payment, found))
    for payment, found in statuses:
        if found.status == "succeeded":
            return record_charge(
                session, provider, invoice, order, ChargeResult(payment.provider_payment_id, "succeeded"), now=now
            )
    debit_failed = False
    try:
        for payment, found in statuses:
            if found.status == "processing":
                continue
            if payment.status == "processing" and found.reported == "requires_payment_method":
                if webhooks.record_provider_status(session, provider.name, payment, "failed", now=now):
                    # We moved it (not its webhook, which settles it itself): settle it here.
                    refreshed = payments_repo.get(session, payment.id)
                    assert refreshed is not None
                    debit_failed = settle_failed_charge(session, refreshed, now=now) or debit_failed
                continue
            reported: PaymentStatus = "canceled" if found.status == "canceled" else "failed"
            webhooks.record_provider_status(session, provider.name, payment, reported, now=now)
        session.commit()
    except BaseException:
        session.rollback()
        raise
    if any(found.status == "processing" for _, found in statuses):
        return "processing"
    if debit_failed and mode != "pay":
        return "payment_failed"  # recorded as that attempt's failure; the schedule moves on
    return "verified"  # (a pay request goes on: the customer asked to be charged now)


def _resolve_unrecorded(
    session: Session,
    provider: PaymentProvider,
    invoice: Invoice,
    order: Order,
    attempt: payments_repo.ChargeAttempt,
    *,
    now: datetime,
    mode: ChargeMode,
) -> "ChargeOutcome | Literal['verified']":
    """An attempt committed long ago whose outcome was never recorded. Its idempotency key may
    have expired, so it is not replayed: the provider is searched for an intent carrying its
    charge_attempt_id. None: it never charged, so it is abandoned ("verified": the caller
    decides again and makes a fresh attempt). Succeeded or processing: recorded like the
    charge's own result. Anything else: canceled if still open, recorded as dead, and the
    caller goes on. Provider errors propagate (the retry job reruns). No transaction is open
    while calling out."""
    intent = find_attempt_intent(provider, charge_attempt_id=attempt.id, order_id=order.id)
    try:
        if intent is None:
            if payments_repo.abandon_attempt(session, attempt.id, now=now):
                _audit_abandoned(session, invoice, attempt, reason="no_intent_at_provider")
            session.commit()
            return "verified"
        found = lookup_intent(provider, intent.id)
        log.info(
            "invoice.unrecorded_attempt_found", charge_attempt_id=attempt.id, intent=intent.id, status=found.status
        )
        if found.status in ("succeeded", "processing"):
            return record_charge(
                session,
                provider,
                invoice,
                order,
                ChargeResult(intent.id, found.status),
                now=now,
                mode=mode,
                charge_attempt_id=attempt.id,
            )
        payments_repo.record_attempt(session, attempt.id, order_id=order.id, provider_payment_id=intent.id, now=now)
        existing = payments_repo.find_by_provider_id(session, provider.name, intent.id)
        if existing is None:
            payments_repo.insert(
                session,
                order_id=order.id,
                provider=provider.name,
                provider_payment_id=intent.id,
                amount_cents=attempt.amount_cents,
                currency=attempt.currency,
                status="canceled",
            )
        else:
            webhooks.record_provider_status(session, provider.name, existing, "canceled", now=now)
        session.commit()
        return "verified"
    except BaseException:
        session.rollback()
        raise


def _audit_abandoned(
    session: Session, invoice: Invoice, attempt: payments_repo.ChargeAttempt, *, reason: str, code: str | None = None
) -> None:
    audit.record(
        session,
        action="charge_attempt.abandoned",
        entity_type="invoice",
        entity_id=invoice.id,
        after={
            "reason": reason,
            "charge_attempt_id": attempt.id,
            "order_id": attempt.order_id,
            "attempted_at": attempt.created_at,
            "code": code,
        },
    )
    log.warning("invoice.attempt_abandoned", invoice_id=invoice.id, charge_attempt_id=attempt.id, reason=reason)


def _charge_plan(
    session: Session, provider: PaymentProvider, plan: _Plan, *, now: datetime, mode: ChargeMode
) -> "ChargeOutcome | Literal['verified']":
    invoice, order, attempt = plan.invoice, plan.order, plan.attempt
    contact = orders_repo.contact(session, order.user_id)
    session.commit()  # end the read snapshot before calling out
    try:
        customer_id = contact.stripe_customer_id
        if not customer_id:
            created = provider.create_customer(
                email=contact.email, name=contact.name, idempotency_key=f"customer:{order.user_id}"
            )
            customer_id = payments_repo.set_customer_id(session, order.user_id, created)
            session.commit()
        result = provider.charge_off_session(
            amount_cents=attempt.amount_cents,
            currency=attempt.currency,
            customer_id=customer_id,
            payment_method_id=attempt.provider_payment_method_id,
            idempotency_key=charge_attempt_key(order.id, attempt.id),
            metadata=charge_metadata(order.id, order.number, attempt.id, invoice_id=invoice.id),
        )
    except ProviderError as exc:
        session.rollback()
        if exc.kind == "invalid_request":
            return _refused(session, plan, exc, now=now, mode=mode)
        # Unknown whether money moved. Record nothing: the attempt stays unrecorded, and the
        # next run, retry or pay request replays the same request and learns the outcome.
        log.warning("invoice.charge_error", invoice_id=invoice.id, order_id=order.id, code=exc.code)
        return "error"
    return record_charge(session, provider, invoice, order, result, now=now, mode=mode, charge_attempt_id=attempt.id)


def _refused(
    session: Session, plan: _Plan, exc: ProviderError, *, now: datetime, mode: ChargeMode
) -> "ChargeOutcome | Literal['verified']":
    """The provider rejected the charge request itself (a card detached since, a bad
    parameter): no intent exists, and replaying it would be rejected again forever. The
    attempt is abandoned. A replay from an earlier run returns "verified" (a fresh attempt on
    the current default card follows); a fresh attempt that is refused is a failed charge."""
    invoice, order, attempt = plan.invoice, plan.order, plan.attempt
    try:
        if payments_repo.abandon_attempt(session, attempt.id, now=now):
            _audit_abandoned(session, invoice, attempt, reason="refused_by_provider", code=exc.code)
        if plan.replay and mode != "pay":
            session.commit()
            return "verified"
        locked = orders_repo.lock(session, order.id)
        assert locked is not None
        if order_state.is_paid(locked.status):  # type: ignore[arg-type]
            session.commit()
            return "skipped"
        audit.record(
            session,
            action="invoice.charge",
            entity_type="invoice",
            entity_id=invoice.id,
            after={"order_id": locked.id, "status": "failed", "failure_code": exc.code, "mode": mode},
        )
        _mark_failed(session, invoice, locked, code=exc.code, message=exc.message, now=now, mode=mode)
        session.commit()
        return "payment_failed"
    except BaseException:
        session.rollback()
        raise


def record_charge(
    session: Session,
    provider: PaymentProvider,
    invoice: Invoice,
    order: Order,
    result: ChargeResult,
    *,
    now: datetime,
    mode: ChargeMode = "run",
    charge_attempt_id: int | None = None,
) -> ChargeOutcome:
    """Step 3, in one transaction. Idempotent: the payments row is unique per provider id, and
    an order a webhook already marked paid is left alone."""
    try:
        if charge_attempt_id is not None:
            payments_repo.record_attempt(
                session, charge_attempt_id, order_id=order.id, provider_payment_id=result.id, now=now
            )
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
        current: PaymentStatus = payment.status  # type: ignore[assignment]
        # A row that existed already (a webhook, or an earlier record of this charge) moves
        # through the state machine; a stale result never moves it backwards.
        new_status = payment_state.next_status(current, result.status) if current != result.status else current
        if new_status != current or result.failure_code or result.failure_message:
            failed = new_status == "failed"
            payments_repo.set_status(
                session,
                payment.id,
                new_status,
                now=now,
                failure_code=result.failure_code if failed or new_status == "requires_action" else None,
                failure_message=result.failure_message if failed or new_status == "requires_action" else None,
            )
        if result.client_secret:
            payments_repo.set_client_secret(session, payment.id, result.client_secret)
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
                "mode": mode,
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
            mode=mode,
        )
        session.commit()
        return "requires_action" if result.status == "requires_action" else "payment_failed"
    except BaseException:
        session.rollback()
        raise


def _mark_failed(
    session: Session, invoice: Invoice, order: Order, *, code: str, message: str, now: datetime, mode: ChargeMode
) -> None:
    """In the caller's transaction, with the order locked: the order is failed and the invoice
    stays open (still owed) on its retry schedule: +1, +3 and +5 days after the first failure,
    an email after each failed automatic attempt, then uncollectible. A failed pay request
    (the customer is looking at the answer) starts the schedule if none is running but sends
    no email and uses up no retry."""
    if order.status == "pending":
        orders_repo.set_status(
            session, order.id, order_state.next_status("pending", "payment_failed"), paid_at=None, now=now
        )
    collection = orders_repo.lock_invoice_collection(session, invoice.id)
    assert collection is not None
    first = collection.first_failed_at or now
    if mode == "retry":
        retries_done = collection.retry_count + 1
        next_at = next_retry_at(first, retries_done)
    elif collection.first_failed_at is None:
        retries_done, next_at = 0, next_retry_at(first, 0)
    else:
        # A rerun of the first charge (a card added since) or a pay request: the schedule
        # stands as it is.
        retries_done, next_at = collection.retry_count, collection.next_retry_at
    final = mode == "retry" and next_at is None
    if collection.status == "open":
        orders_repo.set_invoice_retry(
            session, invoice.id, retry_count=retries_done, next_retry_at=next_at, first_failed_at=first
        )
    if final:
        orders_repo.mark_invoice_uncollectible(session, invoice.id)
        audit.record(
            session,
            action="invoice.uncollectible",
            entity_type="invoice",
            entity_id=invoice.id,
            before={"status": "open", "retry_count": collection.retry_count},
            after={"status": "uncollectible", "retry_count": retries_done, "failure_code": code},
        )
        log.warning("invoice.uncollectible", invoice_id=invoice.id, order_id=order.id)
    if mode == "pay":
        log.info("invoice.pay_failed", invoice_id=invoice.id, order_id=order.id, code=code)
        return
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
            "next_retry_at": next_at.isoformat() if next_at is not None and not final else None,
            "final": final,
            "payment_methods_url": f"{app_url}/account/payment-methods",
            "invoices_url": f"{app_url}/account/invoices",
            "order_url": f"{app_url}/account/orders/{order.number}",
        },
        dedupe_key=(
            f"invoice_payment_failed:{invoice.id}:retry:{retries_done}"
            if mode == "retry"
            else f"invoice_payment_failed:{invoice.id}:{code}"
        ),
    )
    log.warning(
        "invoice.payment_failed", invoice_id=invoice.id, order_id=order.id, code=code, retries_done=retries_done
    )


def settle_failed_charge(session: Session, payment: payments_repo.Payment, *, now: datetime) -> bool:
    """A usage invoice charge that came back `processing` and was then failed by the provider
    (its payment_intent.payment_failed webhook, or a lookup before the next attempt): record
    the failure as if it had come back synchronously, so the retry schedule starts (a first
    charge) or moves on (an automatic retry), with its email. The attempt that made the charge
    decides which; a stale one (the schedule moved on since) changes nothing. In the caller's
    transaction, which holds (or may take) the payment's lock first. Returns True if recorded."""
    order = orders_repo.lock(session, payment.order_id)
    if order is None or order.kind != "invoice" or order_state.is_paid(order.status):  # type: ignore[arg-type]
        return False
    invoice = repo.invoice_for_order(session, order.id)
    if invoice is None or invoice.status not in PAYABLE:
        return False
    collection = orders_repo.lock_invoice_collection(session, invoice.id)
    assert collection is not None
    attempt = payments_repo.attempt_for_intent(session, payment.provider, payment.provider_payment_id)
    mode: ChargeMode | None
    scheduled = collection.first_failed_at is not None
    if attempt is not None and attempt.request_key is not None:
        mode = "pay"
    elif attempt is not None and scheduled and attempt.attempt == collection.retry_count + 1:
        mode = "retry"
    elif attempt is None or attempt.attempt == collection.retry_count:
        mode = "run"
    else:
        mode = None
    if mode is None:
        log.info("invoice.settle_stale", invoice_id=invoice.id, payment_id=payment.id)
        return False
    audit.record(
        session,
        action="invoice.charge",
        entity_type="invoice",
        entity_id=invoice.id,
        after={
            "order_id": order.id,
            "payment_id": payment.id,
            "status": "failed",
            "failure_code": payment.failure_code,
            "mode": mode,
            "settled": True,
        },
    )
    _mark_failed(
        session,
        invoice,
        order,
        code=payment.failure_code or "payment_failed",
        message=payment.failure_message or "The payment didn't go through",
        now=now,
        mode=mode,
    )
    log.info("invoice.settled_failed_charge", invoice_id=invoice.id, payment_id=payment.id, mode=mode)
    return True


# ---------------------------------------------------------------- order.paid -> invoice paid


def on_order_paid(session: Session, order_id: int) -> bool:
    """Mark the order's invoice paid, whichever path paid it (this run, or the provider's
    webhook for an off-session charge that needed the customer). In the caller's transaction."""
    invoice = repo.invoice_for_order(session, order_id)
    if invoice is None:
        return False
    if not repo.set_invoice_status(session, invoice.id, "paid", only_from=("open", "draft", "uncollectible")):
        return False
    orders_repo.clear_invoice_retry(session, invoice.id)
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

INVOICE_RETRY_JOB = "invoice_retry"


def retry_dedupe_key(invoice_id: int, retry_count: int, next_retry_at: datetime) -> str:
    """Once per scheduled retry. The due time is in the key as well as the retry number: the
    jobs dedupe index is permanent (finished and dead jobs too), and a retry that ended without
    moving the schedule (it came back processing and the webhook then failed it, which
    reschedules it) must be enqueueable again once its new time comes."""
    return f"invoice_retry:{invoice_id}:{retry_count}:{next_retry_at.isoformat()}"


DEAD_JOB_STATUSES = frozenset({"dead", "failed"})


MAX_RETRY_RERUNS = 3
RERUNS_EXHAUSTED_REASON = "retry_reruns_exhausted"


def schedule_retries(session: Session, *, now: datetime) -> int:
    """The invoice_retry_scheduler periodic job: enqueue each due automatic retry once,
    however often it fires (`retry_dedupe_key`). Commits.

    A retry whose job went dead (provider errors past its attempt budget) didn't move the
    schedule, and its dedupe key is taken for good, so it would never run again. When the
    retry's newest job is dead the scheduler enqueues a fresh run of it
    ("<key>:rerun:<n>"): the schedule only waits while a job for it is queued, running, or
    has succeeded.

    At most MAX_RETRY_RERUNS reruns: a retry that keeps dying is more likely a bug than an
    outage, so once the last rerun is dead too the retry is flagged invoice.needs_review
    (reason retry_reruns_exhausted, logged at error) and the scheduler leaves it for a
    person (who can retry the dead job from the admin jobs page)."""
    enqueued = 0
    due_retries = orders_repo.invoices_due_for_retry(
        session, now=now, limit=RETRY_BATCH, skip_review_reason=RERUNS_EXHAUSTED_REASON
    )
    for due in due_retries:
        base = retry_dedupe_key(due.invoice_id, due.retry_count, due.next_retry_at)
        payload = {"invoice_id": due.invoice_id, "retry_count": due.retry_count}
        for run in range(MAX_RETRY_RERUNS + 1):
            key = base if run == 0 else f"{base}:rerun:{run}"
            if enqueue(session, INVOICE_RETRY_JOB, payload, dedupe_key=key, run_at=now):
                enqueued += 1
                if run:
                    log.warning("invoice_retry_scheduler.rerun_dead", invoice_id=due.invoice_id, run=run)
                break
            if status_by_dedupe_key(session, key) not in DEAD_JOB_STATUSES:
                break  # a live (or finished) job owns this retry
        else:
            _flag_reruns_exhausted(session, due, last_key=key)
    session.commit()
    if enqueued:
        log.info("invoice_retry_scheduler.enqueued", retries=enqueued)
    return enqueued


def _flag_reruns_exhausted(session: Session, due: orders_repo.DueInvoice, *, last_key: str) -> None:
    audit.record(
        session,
        action="invoice.needs_review",
        entity_type="invoice",
        entity_id=due.invoice_id,
        after={
            "reason": RERUNS_EXHAUSTED_REASON,
            "retry_count": due.retry_count,
            "next_retry_at": due.next_retry_at.isoformat(),
            "reruns": MAX_RETRY_RERUNS,
            "last_dedupe_key": last_key,
        },
    )
    log.error(
        "invoice.needs_review",
        invoice_id=due.invoice_id,
        reason=RERUNS_EXHAUSTED_REASON,
        retry_count=due.retry_count,
        last_dedupe_key=last_key,
    )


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


# ---------------------------------------------------------------- the customer's invoices


@dataclass(frozen=True)
class AccountInvoice:
    summary: repo.InvoiceSummary
    next_retry_at: datetime | None
    action: payments_repo.PendingAction | None


PAYABLE = ("open", "uncollectible")


def account_invoices(
    session: Session, user_id: int, *, after_id: int | None, limit: int
) -> tuple[list[AccountInvoice], int | None]:
    """The customer's finalized invoices, newest first (keyset on id)."""
    rows = [
        r
        for r in repo.list_invoices(session, status=None, user_id=user_id, after_id=after_id, limit=limit + 1)
        if r.invoice.status != "draft"  # a draft exists only inside a run's transaction
    ]
    page = rows[:limit]
    return _with_collection(session, page), (page[-1].invoice.id if len(rows) > limit else None)


def _with_collection(session: Session, rows: list[repo.InvoiceSummary]) -> list[AccountInvoice]:
    collections = orders_repo.invoice_collections(session, [r.invoice.id for r in rows])
    actions = payments_repo.pending_actions(session, [r.invoice.order_id for r in rows if r.invoice.order_id])
    out: list[AccountInvoice] = []
    for r in rows:
        c = collections.get(r.invoice.id)
        out.append(
            AccountInvoice(
                summary=r,
                next_retry_at=c.next_retry_at if c is not None and r.invoice.status == "open" else None,
                action=actions.get(r.invoice.order_id) if r.invoice.order_id else None,
            )
        )
    return out


def account_invoice(session: Session, user_id: int, invoice_id: int) -> AccountInvoice:
    summary = repo.invoice_summary(session, invoice_id)
    if summary is None or summary.invoice.user_id != user_id or summary.invoice.status == "draft":
        raise NotFound("invoice")
    return _with_collection(session, [summary])[0]


@dataclass(frozen=True)
class PayResult:
    outcome: Literal["charged", "payment_failed", "requires_action", "processing"]
    failure_code: str | None
    failure_message: str | None
    invoice: AccountInvoice


def pay_invoice(
    session: Session,
    provider: PaymentProvider,
    user_id: int,
    invoice_id: int,
    *,
    idempotency_key: str | None,
    now: datetime,
) -> PayResult:
    """POST /account/invoices/{id}/pay: charge the customer's default card now. One attempt per
    Idempotency-Key: repeating the request replays (or reports) that attempt, never a second
    charge. 409 invoice_not_payable once it is paid (or void), payment_in_progress while
    another charge of it is running; 502 payment_provider_error if the provider can't be
    reached (the attempt is replayed by the next request with the same key); 409
    no_payment_method without a saved card."""
    key = idempotency.validate_key(idempotency_key)
    current = account_invoice(session, user_id, invoice_id)
    session.commit()
    if current.summary.invoice.status not in PAYABLE or current.summary.order_status not in ("pending", "failed"):
        raise Conflict("invoice_not_payable", "This invoice is already paid")
    has_card = repo.default_payment_method(session, user_id, provider=provider.name) is not None
    session.commit()
    if not has_card:
        raise Conflict("no_payment_method", "Add a card to pay this invoice")
    outcome = charge_invoice(session, provider, invoice_id, now=now, mode="pay", request_key=key)
    if outcome == "error":
        raise AppError("payment_provider_error", "The payment provider couldn't take the payment", status=502)
    if outcome == "skipped" or outcome == "busy":
        after = account_invoice(session, user_id, invoice_id)
        session.commit()
        if after.summary.invoice.status == "paid":
            raise Conflict("invoice_not_payable", "This invoice is already paid")
        raise Conflict("payment_in_progress", "A payment for this invoice is in progress: try again shortly")
    order_id = current.summary.invoice.order_id
    last = payments_repo.latest_for_order(session, order_id) if order_id is not None else None
    failed = outcome == "payment_failed"
    result = PayResult(
        outcome=outcome,
        failure_code=(last.failure_code if last is not None else None) if failed else None,
        failure_message=(last.failure_message if last is not None else None) if failed else None,
        invoice=account_invoice(session, user_id, invoice_id),
    )
    session.commit()
    return result
