"""The renewal job (SPEC "Renewals (the engine)").

renew_subscription runs in three steps, and the provider is never called while a transaction
holds row locks:

1. ONE transaction: lock the subscription row and re-check that it still needs this renewal
   (the job may be stale: another worker renewed it, or a retry already ran). A subscription
   set to cancel at the period end is canceled here, without a charge. Otherwise get or create
   the `renewal` order for the period (period_start = current_period_end; the unique index
   orders_one_renewal_per_period makes it once per period), priced from the subscription's
   price x quantity, its remaining discount periods and current tax, with item snapshots.
   COMMIT.
2. No transaction: charge off-session with an idempotency key derived from the order, the
   attempt and the card ("order:<id>:charge" for the first attempt,
   "order:<id>:charge:<n>:<provider pm id>" for dunning retry n). A worker that dies after
   charging and before recording reruns this step with the same key and gets the same charge
   back, never a second one (C7). The card is in the retry key because the provider rejects a
   key replayed with different parameters: a customer who switches cards mid-retry must get a
   fresh attempt, not an idempotency error on every rerun. While a charge for the period is
   still `processing`, no new attempt is made.
3. ONE transaction: lock payment, order, subscription (the webhook path's lock order, so the
   two can't deadlock), re-check, and record the outcome. Success: payments row, emit
   "payment.succeeded", fulfilment.mark_order_paid (which emits "order.paid": the subscriber
   extends the period from the anchor, idempotently per order). Failure: payments row failed,
   order failed, subscription past_due with the next retry 1, 3, 5 days after the first
   failure and a dunning email each time; after the last retry the subscription is canceled.
   Processing: the attempt is noted ("payment_processing:<payment id>:<attempt>"); if the
   provider later fails it by webhook, the scheduler finds it and `settle_failed_charge`
   records the failure as if it had come back synchronously (dunning starts).

Two workers renewing the same subscription (C6) serialise on the row lock in step 1, share
the period's single order, charge with the same idempotency key, and the second one's step 3
finds the period already advanced and changes nothing.
"""

from datetime import datetime
from typing import Any, Literal

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.domain import order_state, payment_state, subscription_state
from app.domain.billing_periods import next_retry_at, period_discount_cents
from app.domain.lines import DiscountResult, PricedLine
from app.domain.payment_state import PaymentStatus
from app.domain.pricing import price_lines
from app.emails import enqueue_email
from app.events import emit
from app.payments.provider import ChargeResult, PaymentProvider
from app.repositories import orders as orders_repo
from app.repositories import payment_methods as pm_repo
from app.repositories import payments as payments_repo
from app.repositories import subscriptions as repo
from app.repositories.payment_methods import PaymentMethod
from app.repositories.subscriptions import OrderRef, Subscription
from app.schemas.common import Address
from app.services import fulfilment, tax
from app.services import subscriptions as subs

log = structlog.get_logger()

Outcome = Literal[
    "missing",
    "not_due",
    "canceled",
    "renewed",
    "payment_failed",
    "requires_action",
    "processing",
    "no_payment_method",
    "retries_exhausted",
    "stale",
]
Mode = Literal["renew", "retry"]


def charge_key(order_id: int, attempt: int, provider_payment_method_id: str) -> str:
    """Attempt 0 is the renewal itself; attempt n is dunning retry n of the same order, on a
    given card (a retry on another card is another request, so another key)."""
    if attempt == 0:
        return f"order:{order_id}:charge"
    return f"order:{order_id}:charge:{attempt}:{provider_payment_method_id}"


def processing_reason(payment_id: int, attempt: int) -> str:
    return f"payment_processing:{payment_id}:{attempt}"


def settled_reason(payment_id: int) -> str:
    return f"processing_settled:{payment_id}"


def _mode(sub: Subscription, *, now: datetime, period_end: datetime | None, retry_count: int | None) -> Mode | None:
    """Whether this job should still act on the subscription, and how."""
    if sub.status in ("active", "trialing"):
        if retry_count is not None or sub.current_period_end > now:
            return None
        if period_end is not None and period_end != sub.current_period_end:
            return None
        return "renew"
    if sub.status == "past_due":
        if period_end is not None:  # a renewal job for a period that already failed once
            return None
        if retry_count is not None and retry_count != sub.retry_count:
            return None
        return "retry"
    return None


def _attempt(sub: Subscription, mode: Mode) -> int:
    return 0 if mode == "renew" else sub.retry_count + 1


def renew_subscription(
    session: Session,
    provider: PaymentProvider,
    subscription_id: int,
    *,
    now: datetime,
    period_end: datetime | None = None,
    retry_count: int | None = None,
) -> Outcome:
    """Renew (or retry) one subscription. `period_end` / `retry_count` come from the job
    payload and pin it to the period or retry it was enqueued for."""
    # --- step 1: lock, re-check, order ------------------------------------------------------
    sub = _lock_with_order(session, subscription_id)
    if sub is None:
        session.commit()
        return "missing"
    mode = _mode(sub, now=now, period_end=period_end, retry_count=retry_count)
    if mode is None:
        session.commit()
        log.info("renewal.not_due", subscription_id=sub.id, status=sub.status)
        return "not_due"
    order = repo.renewal_order(session, sub.id, sub.current_period_end)
    if order is not None and order_state.is_paid(order.status):  # type: ignore[arg-type]
        # Paid (by a webhook: 3DS completed, or a processing charge settled) but not applied
        # yet: apply it now, even if a cancel was requested meanwhile (the period is paid for;
        # the cancel then ends the subscription at the end of that period).
        subs.apply_renewal_paid(session, order.id)
        session.commit()
        return "renewed"
    if sub.cancel_at_period_end:
        _cancel_at_period_end(session, sub, order, now=now)
        session.commit()
        return "canceled"
    if order is None:
        order = _create_order(session, sub, now=now)
    if order.status == "canceled":
        session.commit()
        log.error("renewal.order_canceled", subscription_id=sub.id, order_id=order.id)
        return "stale"
    if any(p.status == "processing" for p in payments_repo.for_order(session, order.id)):
        # A charge for this period is still settling: never start a second one. Its webhook
        # pays the order, or fails it and the scheduler starts dunning (settle_failed_charge).
        session.commit()
        log.info("renewal.charge_still_processing", subscription_id=sub.id, order_id=order.id)
        return "processing"
    attempt = _attempt(sub, mode)
    if order.total_cents == 0:
        locked = orders_repo.lock(session, order.id)
        assert locked is not None
        fulfilment.mark_order_paid(session, locked, now=now, payment_id=None)
        subs.apply_renewal_paid(session, order.id)
        session.commit()
        return "renewed"
    pm = _payment_method(session, sub)
    if pm is None:
        outcome = _record_failure(session, sub, order, attempt=attempt, reason="no_payment_method", now=now)
        session.commit()
        return outcome
    email, name, customer_id = pm_repo.customer(session, sub.user_id)
    session.commit()

    # --- step 2: charge, outside any transaction ------------------------------------------
    if not customer_id:
        created = provider.create_customer(email=email, name=name, idempotency_key=f"customer:{sub.user_id}")
        customer_id = pm_repo.set_customer_id(session, sub.user_id, created)
        session.commit()
    result = provider.charge_off_session(
        amount_cents=order.total_cents,
        currency=order.currency,
        customer_id=customer_id,
        payment_method_id=pm.provider_payment_method_id,
        idempotency_key=charge_key(order.id, attempt, pm.provider_payment_method_id),
        metadata={"order_id": str(order.id), "order_number": order.number, "subscription_id": str(sub.id)},
    )
    log.info("renewal.charged", subscription_id=sub.id, order_id=order.id, attempt=attempt, status=result.status)

    # --- step 3: record -------------------------------------------------------------------
    outcome = record_charge(session, provider.name, sub.id, order.id, attempt=attempt, result=result, now=now)
    session.commit()
    return outcome


def _lock_with_order(session: Session, subscription_id: int) -> Subscription | None:
    """Lock the subscription, and before it the period's renewal order if there is one: the
    webhook path locks payment, then order, then (through order.paid) the subscription, so
    taking them in the same order here means the two can't deadlock, and the order's status
    can't change under us (a webhook paying it while we cancel it)."""
    peek = repo.get(session, subscription_id)
    if peek is None:
        return None
    existing = repo.renewal_order(session, peek.id, peek.current_period_end)
    if existing is not None:
        orders_repo.lock(session, existing.id)
    sub = repo.lock(session, subscription_id)
    if sub is not None and sub.current_period_end != peek.current_period_end:
        # The period moved between the peek and the lock: lock the current period's order too.
        current = repo.renewal_order(session, sub.id, sub.current_period_end)
        if current is not None:
            orders_repo.lock(session, current.id)
    return sub


def _payment_method(session: Session, sub: Subscription) -> PaymentMethod | None:
    """The subscription's own card if it is still attached, else the user's default."""
    if sub.payment_method_id is not None:
        pm = pm_repo.get_for_user(session, sub.payment_method_id, sub.user_id)
        if pm is not None:
            return pm
    return pm_repo.default_for_user(session, sub.user_id)


def _create_order(session: Session, sub: Subscription, *, now: datetime) -> OrderRef:
    terms = repo.price_terms(session, sub.price_id)
    assert terms is not None and terms.interval is not None
    line = PricedLine(
        price_id=terms.id,
        product_id=terms.product_id,
        product_name=terms.product_name,
        price_kind="recurring",
        unit_amount_cents=terms.amount_cents,
        quantity=sub.quantity,
        interval=terms.interval,
        interval_count=terms.interval_count,
    )
    discount: DiscountResult | None = None
    if sub.discount_id is not None and (sub.discount_periods_remaining is None or sub.discount_periods_remaining > 0):
        d = repo.discount_terms(session, sub.discount_id)
        if d is not None:
            cents = period_discount_cents(
                line.subtotal_cents, kind=d.kind, percent_off=d.percent_off, amount_off_cents=d.amount_off_cents
            )
            discount = DiscountResult(d.id, d.code, [cents])
    address_raw = repo.latest_billing_address(session, sub.user_id)
    address = Address.model_validate(address_raw) if address_raw is not None else None
    tax_result = tax.quote_tax(
        session,
        lines=[line],
        line_discounts=discount.line_discounts if discount is not None else [0],
        address=address,
        now=now,
    )
    totals = price_lines([line], discount, tax_result, currency=terms.currency)
    tax_detail: dict[str, Any] | None = (
        {"jurisdiction": tax_result.jurisdiction, **tax_result.detail}
        if tax_result.jurisdiction or tax_result.detail
        else None
    )
    order_id = repo.insert_renewal_order(
        session,
        user_id=sub.user_id,
        subscription_id=sub.id,
        period_start=sub.current_period_end,
        totals=totals,
        billing_address=address_raw,
        tax_detail=tax_detail,
        now=now,
    )
    if order_id is None:  # can't happen while we hold the subscription lock, but be exact
        existing = repo.renewal_order(session, sub.id, sub.current_period_end)
        assert existing is not None
        return existing
    for line_total in totals.lines:
        repo.insert_renewal_item(
            session, order_id, line_total, tax_jurisdiction=tax_result.jurisdiction, download_url=terms.download_url
        )
    log.info(
        "renewal.order_created",
        subscription_id=sub.id,
        order_id=order_id,
        period_start=sub.current_period_end,
        total_cents=totals.total_cents,
    )
    created = repo.order_ref(session, order_id)
    assert created is not None
    return created


def _cancel_at_period_end(session: Session, sub: Subscription, order: OrderRef | None, *, now: datetime) -> None:
    """End a subscription set to cancel. The caller holds the order's lock (taken before the
    subscription's) and has re-read it, so `order.status` is current: a pending order is
    canceled; a paid one never reaches here (the caller applies it instead)."""
    # An active or trialing subscription ended at its period end; a past-due one ends now.
    ended_at = sub.current_period_end if sub.status in ("active", "trialing") else now
    subs.end_now(
        session,
        sub,
        "period_ended_canceled",
        reason="canceled_at_period_end",
        now=now,
        ended_at=ended_at,
        order_id=order.id if order is not None else None,
    )
    if order is not None and order.status == "pending":
        orders_repo.set_status(session, order.id, order_state.next_status("pending", "cancel"), paid_at=None, now=now)


def record_charge(
    session: Session,
    provider_name: str,
    subscription_id: int,
    order_id: int,
    *,
    attempt: int,
    result: ChargeResult,
    now: datetime,
) -> Outcome:
    """Step 3, in the caller's transaction (not committed here). Safe to run twice for the same
    charge: the payments row is keyed on the provider's id, and paying the order and advancing
    the period are idempotent."""
    ref = repo.order_ref(session, order_id)
    assert ref is not None
    reported: PaymentStatus = result.status
    payment = payments_repo.lock_by_provider_id(session, provider_name, result.id)
    if payment is None:
        payments_repo.insert(
            session,
            order_id=order_id,
            provider=provider_name,
            provider_payment_id=result.id,
            amount_cents=ref.total_cents,
            currency=ref.currency,
            status=reported,
        )
        payment = payments_repo.lock_by_provider_id(session, provider_name, result.id)
        assert payment is not None
        previous: PaymentStatus | None = None
        new_status: PaymentStatus = reported
    else:  # a webhook for this charge got here first, or step 3 is being rerun
        previous = payment.status  # type: ignore[assignment]
        assert previous is not None
        new_status = payment_state.next_status(previous, reported)
    if new_status != previous:
        failed = new_status == "failed"
        payments_repo.set_status(
            session,
            payment.id,
            new_status,
            now=now,
            failure_code=result.failure_code if failed else None,
            failure_message=result.failure_message if failed else None,
        )
    order = orders_repo.lock(session, order_id)
    assert order is not None
    sub = repo.lock(session, subscription_id)
    assert sub is not None
    paid_by_another = any(
        p.status == "succeeded" and p.id != payment.id for p in payments_repo.for_order(session, order_id)
    )
    if previous is None and new_status == "succeeded" and order_state.is_paid(order.status) and not paid_by_another:  # type: ignore[arg-type]
        # Another run of this step (a second worker on the same charge) inserted this payment
        # and paid the order while we waited on the row: it is the same money, already recorded.
        previous = "succeeded"

    if new_status == "succeeded":
        if previous != "succeeded":
            audit.record(
                session,
                action="payment.succeeded",
                entity_type="payment",
                entity_id=payment.id,
                before={"status": previous},
                after={"status": "succeeded", "order_id": order_id, "amount_cents": ref.total_cents},
            )
            emit(session, "payment.succeeded", payment_id=payment.id, order_id=order_id)
        if order.status == "canceled":
            # Money moved for an order we had given up on: a person must refund or reinstate.
            audit.record(
                session,
                action="payment.needs_review",
                entity_type="payment",
                entity_id=payment.id,
                after={"reason": "paid_after_cancel", "order_id": order_id, "subscription_id": subscription_id},
            )
            log.error("renewal.paid_after_cancel", order_id=order_id, payment_id=payment.id)
            return "stale"
        if paid_by_another and order_state.is_paid(order.status):  # type: ignore[arg-type]
            # Another attempt (or a webhook) paid this period first: this money is a second
            # payment. The payment.succeeded subscriber flags it for review; nothing to apply.
            subs.apply_renewal_paid(session, order_id)
            return "stale"
        fulfilment.mark_order_paid(session, order, now=now, payment_id=payment.id)
        subs.apply_renewal_paid(session, order_id)  # no-op when order.paid already applied it
        return "renewed"

    if order_state.is_paid(order.status):  # type: ignore[arg-type]
        return "stale"  # another attempt, or a webhook, already paid this period
    expected_attempt = 0 if sub.status in ("active", "trialing") else sub.retry_count + 1
    if (
        not subscription_state.is_live(sub.status)
        or sub.current_period_end != ref.period_start
        or expected_attempt != attempt
    ):
        log.info("renewal.stale_result", subscription_id=sub.id, order_id=order_id, attempt=attempt)
        return "stale"
    if new_status == "processing":
        # The webhook will settle it. Note the attempt, so a later failure can start dunning.
        reason = processing_reason(payment.id, attempt)
        if not repo.has_event(session, sub.id, order_id=order_id, reason=reason):
            subs.note(session, sub, reason=reason, now=now, order_id=order_id)
        return "processing"
    if new_status == "failed":
        _fail_order(session, ref, failure_code=result.failure_code, now=now)
    reason = "authentication_required" if new_status == "requires_action" else (result.failure_code or "card_declined")
    return _record_failure(session, sub, ref, attempt=attempt, reason=reason, now=now)


def settle_failed_charge(session: Session, subscription_id: int, payment_id: int, *, now: datetime) -> Outcome:
    """A renewal charge that came back `processing` and was later failed by the provider's
    webhook: record the failure exactly as a synchronous one (past due, retry schedule, dunning
    email). Idempotent per payment (a `processing_settled:<payment id>` event); a payment that
    isn't failed, or an order or period that moved on, changes nothing. Commits."""
    attempt_info = repo.processing_attempt(session, subscription_id, payment_id)
    if attempt_info is None:
        session.commit()
        return "missing"
    # Lock order: payment, order, subscription (as the webhook path).
    payment = payments_repo.lock_by_provider_id(session, attempt_info.provider, attempt_info.provider_payment_id)
    order_row = orders_repo.lock(session, attempt_info.order_id)
    sub = repo.lock(session, subscription_id)
    ref = repo.order_ref(session, attempt_info.order_id)
    if payment is None or order_row is None or sub is None or ref is None:
        session.commit()
        return "missing"
    settled = settled_reason(payment.id)
    if repo.has_event(session, sub.id, order_id=ref.id, reason=settled):
        session.commit()
        return "not_due"
    if (
        payment.status != "failed"
        or order_state.is_paid(ref.status)  # type: ignore[arg-type]
        or not subscription_state.is_live(sub.status)
        or sub.current_period_end != ref.period_start
    ):
        session.commit()
        log.info("renewal.settle_stale", subscription_id=sub.id, payment_id=payment.id, status=payment.status)
        return "stale"
    subs.note(session, sub, reason=settled, now=now, order_id=ref.id)
    expected_attempt = 0 if sub.status in ("active", "trialing") else sub.retry_count + 1
    if expected_attempt != attempt_info.attempt:
        session.commit()
        log.info("renewal.settle_stale_attempt", subscription_id=sub.id, payment_id=payment.id)
        return "stale"
    _fail_order(session, ref, failure_code=payment.failure_code, now=now)
    if sub.cancel_at_period_end:
        # Canceled while the charge was settling: end it rather than dun for a period the
        # customer asked not to pay for.
        _cancel_at_period_end(session, sub, repo.order_ref(session, ref.id), now=now)
        session.commit()
        return "canceled"
    outcome = _record_failure(
        session, sub, ref, attempt=attempt_info.attempt, reason=payment.failure_code or "card_declined", now=now
    )
    session.commit()
    log.info("renewal.settled_failed_charge", subscription_id=sub.id, payment_id=payment.id, outcome=outcome)
    return outcome


def _fail_order(session: Session, order: OrderRef, *, failure_code: str | None, now: datetime) -> None:
    current: order_state.OrderStatus = order.status  # type: ignore[assignment]
    new = order_state.next_status(current, "payment_failed")
    if new == current:
        return
    orders_repo.set_status(session, order.id, new, paid_at=None, now=now)
    audit.record(
        session,
        action="order.failed",
        entity_type="order",
        entity_id=order.id,
        before={"status": current},
        after={"status": new, "failure_code": failure_code},
    )


def _record_failure(
    session: Session, sub: Subscription, order: OrderRef, *, attempt: int, reason: str, now: datetime
) -> Outcome:
    """Dunning bookkeeping for a failed attempt on `order` (the period's renewal order). The
    retry schedule counts from the first failure, which is when the order was created."""
    if reason == "no_payment_method":
        _fail_order(session, order, failure_code=reason, now=now)
    retries_done = 0 if attempt == 0 else sub.retry_count + 1
    first_failure = order.created_at
    if attempt > 0:
        next_at = next_retry_at(first_failure, retries_done)
        if next_at is None:
            subs.end_now(session, sub, "retries_exhausted", reason="retries_exhausted", now=now, order_id=order.id)
            return "retries_exhausted"
    else:
        next_at = next_retry_at(first_failure, 0)
    assert next_at is not None
    next_at = max(next_at, now)
    subs.transition(session, sub, "payment_failed", reason=f"payment_failed:{reason}", order_id=order.id, now=now)
    repo.set_past_due(session, sub.id, retry_count=retries_done, next_retry_at=next_at, now=now)
    audit.record(
        session,
        action="subscription.past_due",
        entity_type="subscription",
        entity_id=sub.id,
        before={"status": sub.status, "retry_count": sub.retry_count},
        after={"status": "past_due", "retry_count": retries_done, "next_retry_at": next_at, "reason": reason},
    )
    _dunning_email(session, sub, order, attempt=attempt, reason=reason, next_retry=next_at)
    if reason == "no_payment_method":
        return "no_payment_method"
    if reason == "authentication_required":
        return "requires_action"
    return "payment_failed"


def _dunning_email(
    session: Session, sub: Subscription, order: OrderRef, *, attempt: int, reason: str, next_retry: datetime
) -> None:
    email, name = repo.user_contact(session, sub.user_id)
    terms = repo.price_terms(session, sub.price_id)
    enqueue_email(
        session,
        to=email,
        template="dunning",
        context={
            "name": name,
            "product_name": terms.product_name if terms else "",
            "amount_cents": order.total_cents,
            "currency": order.currency,
            "reason": reason,
            "attempt": attempt,
            "next_retry_at": next_retry.isoformat(),
            "url": f"{get_settings().app_url}/account/subscriptions",
        },
        dedupe_key=f"dunning:{sub.id}:{order.id}:{attempt}",
    )
