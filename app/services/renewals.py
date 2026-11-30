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
   Before anything is charged, step 1 also settles this period's earlier attempts:
   - an intent that is not final (3D Secure pending, a debit `processing`) is looked up at the
     provider first (`_verify_open_intents`): succeeded means the period is paid (recorded,
     nothing charged), processing means wait, and any other open intent (requires_action, or
     the requires_payment_method Stripe leaves an off-session 3DS decline in) is canceled
     before the retry, so it can't be paid later on top of it;
   - a `charge_attempts` row with no intent recorded means a worker charged (or was about to)
     and died before step 3: that exact request is replayed (same key, card and amount), never
     a new one on whatever card is current. If the replay didn't collect and the customer has
     switched cards since, a fresh attempt on the new card follows in the same run.
   An unrecorded attempt older than the provider's idempotency window is not replayed: the
   provider is searched for an intent carrying its charge_attempt_id (`_resolve_unrecorded`);
   none means it never charged (abandoned, a fresh attempt follows), one is recorded. A
   replay the provider rejects outright (invalid_request: the old card was detached) is
   abandoned too, so it can't block the current card.
   A comp subscription (redeem code or admin grant, never paid by card) with no card the
   customer added or chose since it started ends quietly here instead
   (docs/decisions/0008-comp-subscriptions.md). Otherwise a new `charge_attempts` row
   (attempt number, card, amount) is inserted. COMMIT.
2. No transaction: charge off-session with the attempt's idempotency key
   ("order:<id>:attempt:<charge attempt id>") and metadata naming the order and the attempt,
   so a webhook that arrives before step 3 is matched to both (C7). The key is per attempt
   row, not per card: the row stores the card, so a replay can never send different
   parameters under the same key.
3. ONE transaction: lock payment, order, subscription (the webhook path's lock order, so the
   two can't deadlock), re-check, and record the outcome. Success: payments row, emit
   "payment.succeeded", fulfilment.mark_order_paid (which emits "order.paid": the subscriber
   extends the period from the anchor, idempotently per order). Failure: payments row failed,
   order failed, subscription past_due with the next retry 1, 3, 5 days after the first
   failure and a dunning email each time; after the last retry the subscription is canceled.
   Requires action (3D Secure): recorded like a failure (past due, dunning email), and the
   payment keeps the intent's client_secret: GET /account/subscriptions hands it to the
   frontend (stripe.confirmCardPayment) and the payment_intent.succeeded webhook pays the
   order. Processing: the attempt is noted ("payment_processing:<payment id>:<attempt>"); if the
   provider later fails it by webhook, the scheduler finds it and `settle_failed_charge`
   records the failure as if it had come back synchronously (dunning starts).

Two workers renewing the same subscription (C6) serialise on the row lock in step 1, share
the period's single order, charge with the same idempotency key, and the second one's step 3
finds the period already advanced and changes nothing.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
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
from app.repositories import payment_methods as pm_repo
from app.repositories import payments as payments_repo
from app.repositories import subscriptions as repo
from app.repositories.payment_methods import PaymentMethod
from app.repositories.subscriptions import OrderRef, Subscription
from app.schemas.common import Address
from app.services import fulfilment, tax, webhooks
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
    "comp_ended",
    "stale",
]
Mode = Literal["renew", "retry"]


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


@dataclass(frozen=True)
class _Verify:
    """Step 1 found intents for this period that are not final (3D Secure pending, a debit
    settling): ask the provider where they stand before anything else is charged."""

    subscription_id: int
    order_id: int
    payments: list[payments_repo.Payment]
    attempt: int


@dataclass(frozen=True)
class _Charge:
    """Step 1 committed this attempt (new, or one a crashed worker never recorded): charge it."""

    subscription_id: int
    order: OrderRef
    user_id: int
    attempt: payments_repo.ChargeAttempt
    # The card the subscription would be charged on now. When a replayed attempt was on another
    # card (the customer switched after a crash) and it didn't collect, a fresh attempt follows.
    current_card: str | None
    # An attempt an earlier run committed and never recorded (vs one made in this run).
    replay: bool = False


@dataclass(frozen=True)
class _Resolve:
    """Step 1 found an unrecorded attempt too old to replay (its idempotency key may have
    expired at the provider): find what it did by its metadata before anything else."""

    subscription_id: int
    order: OrderRef
    attempt: payments_repo.ChargeAttempt


MAX_PASSES = 4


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
    for _ in range(MAX_PASSES):
        plan = _prepare(session, subscription_id, now=now, period_end=period_end, retry_count=retry_count)
        if isinstance(plan, _Verify):
            settled = _verify_open_intents(session, provider, plan, now=now)
            if settled is not None:
                return settled
            continue  # the stale intents are settled: step 1 again, from the current state
        if isinstance(plan, _Charge):
            charged = _charge(session, provider, plan, now=now)
            if charged is not None:
                return charged
            continue  # a replayed attempt on an old card didn't collect: a fresh one follows
        if isinstance(plan, _Resolve):
            resolved = _resolve_unrecorded(session, provider, plan, now=now)
            if resolved is not None:
                return resolved
            continue  # the old attempt is settled (it never charged, or its intent is dead)
        return plan
    log.error("renewal.too_many_passes", subscription_id=subscription_id)
    return "stale"


def _prepare(
    session: Session,
    subscription_id: int,
    *,
    now: datetime,
    period_end: datetime | None,
    retry_count: int | None,
) -> "Outcome | _Verify | _Charge | _Resolve":
    """Step 1, one transaction (committed on every return): lock, re-check, get or create the
    period's order, and decide what step 2 charges."""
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
    pm = _payment_method(session, sub)
    comp = _is_charged_comp(session, sub)
    if comp:
        # A comp renews only on a card the customer added or chose since it started, never
        # on one they happened to have saved before (docs/decisions/0008-comp-subscriptions.md).
        pm = subs.comp_card(session, sub)
    if pm is None and comp:
        subs.end_comp(session, sub, order_id=order.id if order is not None else None, now=now)
        if order is not None and order.status == "pending":
            orders_repo.set_status(
                session, order.id, order_state.next_status("pending", "cancel"), paid_at=None, now=now
            )
        session.commit()
        return "comp_ended"
    if order is None:
        order = _create_order(session, sub, now=now)
    if order.status == "canceled":
        session.commit()
        log.error("renewal.order_canceled", subscription_id=sub.id, order_id=order.id)
        return "stale"
    attempt = _attempt(sub, mode)
    open_payments = [p for p in payments_repo.for_order(session, order.id) if p.status in OPEN_STATUSES]
    if open_payments:
        # An earlier attempt for this period is still waiting (3D Secure) or settling: never
        # start another before the provider says where it stands.
        session.commit()
        return _Verify(sub.id, order.id, open_payments, attempt)
    if order.total_cents == 0:
        locked = orders_repo.lock(session, order.id)
        assert locked is not None
        fulfilment.mark_order_paid(session, locked, now=now, payment_id=None)
        subs.apply_renewal_paid(session, order.id)
        session.commit()
        return "renewed"
    current_card = pm.provider_payment_method_id if pm is not None else None
    previous = payments_repo.latest_attempt(session, order.id)
    if previous is not None and previous.unrecorded:
        # A worker charged (or was about to) and died before recording: replay that exact
        # request (same key, card and amount) to learn its outcome. Never a new charge first.
        session.commit()
        if now - previous.created_at > REPLAY_WINDOW:
            # The provider forgets idempotency keys after a day, so a replay now could charge
            # again: look the attempt up by its metadata instead.
            return _Resolve(sub.id, order, previous)
        return _Charge(sub.id, order, sub.user_id, previous, current_card, replay=True)
    if pm is None:
        outcome = _record_failure(session, sub, order, attempt=attempt, reason="no_payment_method", now=now)
        session.commit()
        return outcome
    new_attempt = payments_repo.insert_attempt(
        session,
        order_id=order.id,
        attempt=attempt,
        provider=pm.provider,
        provider_payment_method_id=pm.provider_payment_method_id,
        amount_cents=order.total_cents,
        currency=order.currency,
        now=now,
    )
    session.commit()
    return _Charge(sub.id, order, sub.user_id, new_attempt, current_card)


OPEN_STATUSES = frozenset({"requires_action", "processing"})
# Stripe keeps an idempotency key for 24 hours; replay well inside that.
REPLAY_WINDOW = timedelta(hours=23)


def _is_charged_comp(session: Session, sub: Subscription) -> bool:
    """A comp subscription (redeem code or admin grant, never paid by card) with something to
    charge at this renewal (docs/decisions/0008-comp-subscriptions.md)."""
    if not repo.is_comp(session, sub.id):
        return False
    v = repo.view(session, sub.id)
    _, amount = subs.next_charge(v) if v is not None else (None, None)
    return bool(amount)


def _resolve_unrecorded(
    session: Session, provider: PaymentProvider, plan: _Resolve, *, now: datetime
) -> Outcome | None:
    """An attempt committed long ago whose outcome was never recorded (the worker died, or the
    provider call failed and the job gave up). Its idempotency key may have expired, so it is
    not replayed: the provider is searched for an intent carrying its charge_attempt_id.

    - none: the attempt never created one. It is marked abandoned and the caller continues
      with a fresh attempt.
    - succeeded or processing: recorded like the charge's own result.
    - anything else: canceled first if still open (it could otherwise be paid on top of the
      next attempt), recorded as dead, and the caller continues with a fresh attempt.

    Provider errors propagate (the job retries). No transaction is open while calling out."""
    attempt = plan.attempt
    intent = find_attempt_intent(provider, charge_attempt_id=attempt.id, order_id=attempt.order_id)
    if intent is None:
        if payments_repo.abandon_attempt(session, attempt.id, now=now):
            _audit_abandoned(session, attempt, reason="no_intent_at_provider", subscription_id=plan.subscription_id)
        session.commit()
        return None
    found = lookup_intent(provider, intent.id)
    log.info("renewal.unrecorded_attempt_found", charge_attempt_id=attempt.id, intent_id=intent.id, status=found.status)
    if found.status in ("succeeded", "processing"):
        outcome = record_charge(
            session,
            provider.name,
            plan.subscription_id,
            attempt.order_id,
            attempt=attempt.attempt,
            result=ChargeResult(intent.id, found.status),
            now=now,
            charge_attempt_id=attempt.id,
        )
        session.commit()
        return outcome
    _record_dead_attempt(session, provider.name, attempt, intent.id, now=now)
    session.commit()
    return None


def _audit_abandoned(
    session: Session,
    attempt: payments_repo.ChargeAttempt,
    *,
    reason: str,
    subscription_id: int,
    code: str | None = None,
) -> None:
    audit.record(
        session,
        action="charge_attempt.abandoned",
        entity_type="order",
        entity_id=attempt.order_id,
        after={
            "reason": reason,
            "charge_attempt_id": attempt.id,
            "subscription_id": subscription_id,
            "attempt": attempt.attempt,
            "attempted_at": attempt.created_at,
            "code": code,
        },
    )
    log.warning("renewal.attempt_abandoned", charge_attempt_id=attempt.id, reason=reason, code=code)


def _record_dead_attempt(
    session: Session, provider_name: str, attempt: payments_repo.ChargeAttempt, intent_id: str, *, now: datetime
) -> None:
    """An old attempt's intent that never collected and can't any more (canceled, or failed):
    keep its payment row, tie the attempt to it, and dun for nothing (the next attempt does)."""
    payments_repo.record_attempt(session, attempt.id, order_id=attempt.order_id, provider_payment_id=intent_id, now=now)
    if payments_repo.find_by_provider_id(session, provider_name, intent_id) is None:
        payments_repo.insert(
            session,
            order_id=attempt.order_id,
            provider=provider_name,
            provider_payment_id=intent_id,
            amount_cents=attempt.amount_cents,
            currency=attempt.currency,
            status="canceled",
        )
    else:
        payment = payments_repo.find_by_provider_id(session, provider_name, intent_id)
        assert payment is not None
        webhooks.record_provider_status(session, provider_name, payment, "canceled", now=now)


def _verify_open_intents(
    session: Session, provider: PaymentProvider, plan: _Verify, *, now: datetime
) -> Outcome | None:
    """Ask the provider about this period's open intents (no transaction while calling):

    - succeeded (the customer completed 3DS, a debit settled; the webhook isn't here yet):
      record it; the period is paid and nothing else is charged;
    - processing: still settling, so wait (its webhook pays it or fails it; see
      settle_failed_charge);
    - anything else not final (requires_action, or the requires_payment_method Stripe leaves
      an off-session 3DS decline in): abandoned by the customer since the last attempt, so
      `lookup_intent` cancels it before the retry, or it could still be paid on top of it;
    - a `processing` payment whose intent the provider reports requires_payment_method: the
      debit failed (the webhook isn't here yet), recorded as failed for settle_failed_charge.

    Returns an outcome to stop with, or None when every open intent is now final and unpaid."""
    session.commit()
    results: list[tuple[payments_repo.Payment, IntentLookup]] = []
    for payment in plan.payments:
        found = lookup_intent(provider, payment.provider_payment_id)
        log.info(
            "renewal.open_intent_looked_up",
            order_id=plan.order_id,
            payment_id=payment.id,
            reported=found.reported,
            status=found.status,
        )
        results.append((payment, found))

    for payment, found in results:
        if found.status == "succeeded":
            outcome = record_charge(
                session,
                provider.name,
                plan.subscription_id,
                plan.order_id,
                attempt=plan.attempt,
                result=ChargeResult(payment.provider_payment_id, "succeeded"),
                now=now,
            )
            session.commit()
            return outcome

    def debit_failed(payment: payments_repo.Payment, found: IntentLookup) -> bool:
        return payment.status == "processing" and found.reported == "requires_payment_method"

    if any(found.status == "processing" for _, found in results):
        for payment, found in results:
            if debit_failed(payment, found):
                webhooks.record_provider_status(session, provider.name, payment, "failed", now=now)
        session.commit()
        log.info("renewal.charge_still_processing", subscription_id=plan.subscription_id, order_id=plan.order_id)
        return "processing"
    for payment, found in results:
        if debit_failed(payment, found):
            # Failed at the provider, the webhook not here yet: record it as the webhook would;
            # the scheduler then starts dunning for it (settle_failed_charge).
            webhooks.record_provider_status(session, provider.name, payment, "failed", now=now)
            session.commit()
            return "processing"
        webhooks.record_provider_status(
            session, provider.name, payment, "canceled" if found.status == "canceled" else "failed", now=now
        )
    session.commit()
    return None


def _charge(session: Session, provider: PaymentProvider, plan: _Charge, *, now: datetime) -> Outcome | None:
    """Steps 2 and 3. Returns None when a replayed attempt on a card the customer has since
    replaced didn't collect: its result is recorded, and the caller makes a fresh attempt."""
    order, attempt = plan.order, plan.attempt
    email, name, customer_id = pm_repo.customer(session, plan.user_id)
    session.commit()

    # --- step 2: charge, outside any transaction ------------------------------------------
    if not customer_id:
        created = provider.create_customer(email=email, name=name, idempotency_key=f"customer:{plan.user_id}")
        customer_id = pm_repo.set_customer_id(session, plan.user_id, created)
        session.commit()
    try:
        result = provider.charge_off_session(
            amount_cents=attempt.amount_cents,
            currency=attempt.currency,
            customer_id=customer_id,
            payment_method_id=attempt.provider_payment_method_id,
            idempotency_key=charge_attempt_key(order.id, attempt.id),
            metadata=charge_metadata(order.id, order.number, attempt.id, subscription_id=plan.subscription_id),
        )
    except ProviderError as exc:
        if exc.kind != "invalid_request":
            raise  # outcome unknown: the attempt stays unrecorded and the job's retry replays it
        return _refused(session, plan, exc, now=now)
    log.info(
        "renewal.charged",
        subscription_id=plan.subscription_id,
        order_id=order.id,
        attempt=attempt.attempt,
        charge_attempt_id=attempt.id,
        status=result.status,
    )

    # --- step 3: record -------------------------------------------------------------------
    superseded = attempt.provider_payment_method_id != plan.current_card and plan.current_card is not None
    if superseded and result.status in ("failed", "requires_action"):
        _record_superseded(session, provider.name, attempt, result, now=now)
        session.commit()
        return None
    outcome = record_charge(
        session,
        provider.name,
        plan.subscription_id,
        order.id,
        attempt=attempt.attempt,
        result=result,
        now=now,
        charge_attempt_id=attempt.id,
    )
    session.commit()
    return outcome


def _refused(session: Session, plan: _Charge, exc: ProviderError, *, now: datetime) -> Outcome | None:
    """The provider rejected the charge request itself (a card detached since, a bad
    parameter): no intent exists and replaying it would be rejected again, forever. The
    attempt is abandoned. A replay from an earlier run returns None, so the caller makes a
    fresh attempt on the current card; a fresh attempt that is refused is a failed charge
    (dunning, with the provider's code)."""
    attempt = plan.attempt
    if payments_repo.abandon_attempt(session, attempt.id, now=now):
        _audit_abandoned(
            session, attempt, reason="refused_by_provider", subscription_id=plan.subscription_id, code=exc.code
        )
    if plan.replay:
        session.commit()
        return None
    orders_repo.lock(session, attempt.order_id)
    sub = repo.lock(session, plan.subscription_id)
    ref = repo.order_ref(session, attempt.order_id)
    assert sub is not None and ref is not None
    expected_attempt = 0 if sub.status in ("active", "trialing") else sub.retry_count + 1
    if (
        order_state.is_paid(ref.status)  # type: ignore[arg-type]
        or not subscription_state.is_live(sub.status)
        or sub.current_period_end != ref.period_start
        or expected_attempt != attempt.attempt
    ):
        session.commit()
        return "stale"
    _fail_order(session, ref, failure_code=exc.code, now=now)
    outcome = _record_failure(session, sub, ref, attempt=attempt.attempt, reason=exc.code, now=now)
    session.commit()
    return outcome


def _record_superseded(
    session: Session,
    provider_name: str,
    attempt: payments_repo.ChargeAttempt,
    result: ChargeResult,
    *,
    now: datetime,
) -> None:
    """A replayed attempt on the customer's old card that didn't collect: keep its payment row
    (an open 3DS intent is then canceled before the next charge) without dunning for it."""
    payment = payments_repo.insert(
        session,
        order_id=attempt.order_id,
        provider=provider_name,
        provider_payment_id=result.id,
        amount_cents=attempt.amount_cents,
        currency=attempt.currency,
        status=result.status,
    )
    if result.status == "failed":
        payments_repo.set_status(
            session,
            payment.id,
            "failed",
            now=now,
            failure_code=result.failure_code,
            failure_message=result.failure_message,
        )
    if result.client_secret:
        payments_repo.set_client_secret(session, payment.id, result.client_secret)
    payments_repo.record_attempt(session, attempt.id, order_id=attempt.order_id, provider_payment_id=result.id, now=now)
    log.info(
        "renewal.superseded_attempt", order_id=attempt.order_id, charge_attempt_id=attempt.id, status=result.status
    )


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
    charge_attempt_id: int | None = None,
) -> Outcome:
    """Step 3, in the caller's transaction (not committed here). Safe to run twice for the same
    charge: the payments row is keyed on the provider's id, and paying the order and advancing
    the period are idempotent. The charge attempt (if any) is tied to the provider's intent,
    and a 3D Secure charge keeps its client secret for the account pages."""
    ref = repo.order_ref(session, order_id)
    assert ref is not None
    reported: PaymentStatus = result.status
    if charge_attempt_id is not None:
        payments_repo.record_attempt(
            session, charge_attempt_id, order_id=order_id, provider_payment_id=result.id, now=now
        )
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
    if result.client_secret:
        payments_repo.set_client_secret(session, payment.id, result.client_secret)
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
