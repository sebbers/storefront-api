"""Provider webhooks: receive in the request, process in the worker.

`receive` (POST /webhooks/stripe) stores the verified event in webhook_events with
ON CONFLICT (provider, event_id) DO NOTHING and, in the same transaction, enqueues a
`process_webhook` job deduped on the event id. A redelivered event inserts nothing and
enqueues nothing (C1). Nothing is processed inline: the provider gets its 200 fast.

`process` (the job) locks the stored event; if it is already processed it stops (C1 again,
for a job that runs twice). Otherwise it locks the payment, applies the payment and order
state machines (stale or duplicate transitions are ignored: C8) and, on success, fulfils the
order, all in the job's one transaction. Then it marks the event processed.

Saved cards: when payment_intent.succeeded pays an order with recurring lines, or
setup_intent.succeeded completes a free-trial checkout, the card is saved to payment_methods
and becomes the user's default before the order is marked paid, so "order.paid" subscribers
(subscriptions, which read the default card) charge the card entered at checkout. A
setup_intent.succeeded without a payment method pays nothing and is flagged. The card's
details come from the provider, fetched by `card_to_save` BEFORE the job locks anything: no
provider call while holding row locks.

Off-session 3D Secure: Stripe declines an off-session charge that needs authentication with a
402 and then sends payment_intent.payment_failed with last_payment_error.code
"authentication_required", the intent in requires_payment_method. For a renewal or usage
invoice that is not a failure the customer can't fix: they can still confirm that intent.
The payment is kept in requires_action, with the event's client_secret, so the account pages
keep offering stripe.confirmCardPayment (`_reported_status`).

A usage invoice charge that came back `processing` and is then failed by its webhook gets the
same failure bookkeeping as a synchronous decline (invoicing.settle_failed_charge: the retry
schedule starts or moves on, with its email). Renewals do the same through the scheduler
(renewals.settle_failed_charge).

Refunds: charge.refunded (each refund it lists) and refund events (charge.refund.updated,
refund.created/updated/failed) are reconciled by services/refunds.reconcile.
"""

from datetime import datetime
from typing import Any, Literal

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.domain import order_state, payment_state
from app.domain.payment_state import PaymentStatus
from app.errors import Conflict, NotFound
from app.events import emit
from app.jobs.queue import enqueue
from app.payments.fake import FakeProvider
from app.payments.provider import CardDetails, PaymentProvider, WebhookEvent
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.repositories.payments import Payment, StoredEvent
from app.services import fulfilment, refunds

log = structlog.get_logger()

INTENT_EVENTS: dict[str, PaymentStatus] = {
    "payment_intent.succeeded": "succeeded",
    "payment_intent.payment_failed": "failed",
    "payment_intent.processing": "processing",
    "payment_intent.requires_action": "requires_action",
    "payment_intent.canceled": "canceled",
}


def receive(session: Session, *, provider: str, event: WebhookEvent) -> bool:
    """Store and enqueue, then commit. Returns False for a duplicate delivery."""
    event_row = payments_repo.insert_event(
        session, provider=provider, event_id=event.id, type=event.type, payload=event.raw or {"data": event.data}
    )
    if event_row is not None:
        enqueue(
            session,
            "process_webhook",
            {"webhook_event_id": event_row},
            dedupe_key=f"webhook:{provider}:{event.id}",
        )
    session.commit()
    log.info("webhook.received", provider=provider, event_id=event.id, type=event.type, duplicate=event_row is None)
    return event_row is not None


SETUP_SUCCEEDED = "setup_intent.succeeded"
# Events whose object is a refund (charge.refunded's object is the charge, handled apart).
REFUND_EVENTS = frozenset({"charge.refund.updated", "refund.created", "refund.updated", "refund.failed"})


def _payment_method_id(obj: dict[str, Any]) -> str | None:
    pm = obj.get("payment_method")
    if isinstance(pm, dict):
        pm = pm.get("id")
    return pm if isinstance(pm, str) and pm else None


def card_to_save(
    session: Session, provider: PaymentProvider, webhook_event_id: int, *, payment_provider: str
) -> CardDetails | None:
    """The card this event will save, fetched from the provider now, before `process` locks
    anything. Reads only, then ends its transaction before calling out. None when the event
    saves no card (already processed, no payment method, an order without recurring lines)."""
    stored = payments_repo.get_event(session, webhook_event_id)
    pm: str | None = None
    if stored is not None and stored.processed_at is None:
        obj: dict[str, Any] = stored.payload.get("data", {}).get("object", {})
        candidate = _payment_method_id(obj)
        if candidate and stored.type == SETUP_SUCCEEDED:
            pm = candidate
        elif candidate and stored.type == "payment_intent.succeeded":
            payment = payments_repo.find_by_provider_id(session, payment_provider, str(obj.get("id", "")))
            order_id = payment.order_id if payment is not None else _metadata_order_id(obj)
            if order_id is not None and _saves_card(session, order_id):
                pm = candidate
    session.commit()
    return provider.get_payment_method(pm) if pm else None


def process(
    session: Session,
    webhook_event_id: int,
    *,
    payment_provider: str,
    now: datetime,
    card: CardDetails | None = None,
) -> None:
    """Handle one stored event in the caller's transaction (the job's). `card` is what
    `card_to_save` fetched for this event, if anything."""
    stored = payments_repo.lock_event(session, webhook_event_id)
    if stored is None:
        log.warning("webhook.missing", webhook_event_id=webhook_event_id)
        return
    if stored.processed_at is not None:
        log.info("webhook.already_processed", event_id=stored.event_id)
        return

    obj: dict[str, Any] = stored.payload.get("data", {}).get("object", {})
    note: str | None = None
    if stored.type in INTENT_EVENTS:
        note = _apply_intent_event(
            session,
            obj,
            INTENT_EVENTS[stored.type],
            stored=stored,
            provider=payment_provider,
            now=now,
            card=card,
        )
    elif stored.type == SETUP_SUCCEEDED:
        note = _apply_setup_succeeded(session, obj, stored=stored, provider=payment_provider, card=card, now=now)
    elif stored.type == "charge.refunded":
        note = _apply_charge_refunded(session, obj, provider=payment_provider, now=now)
    elif stored.type in REFUND_EVENTS:
        note = refunds.reconcile(session, obj, provider=payment_provider, intent_id=None, now=now)
    else:
        log.info("webhook.ignored_type", type=stored.type)
    payments_repo.mark_event_processed(session, webhook_event_id, now=now, note=note)


def _saves_card(session: Session, order_id: int) -> bool:
    """Only a checkout with recurring lines saves the card it was paid with. A renewal or
    invoice was charged off-session on a card that is already saved (and may no longer be the
    customer's choice: it must not become their default again)."""
    order = orders_repo.get(session, order_id)
    return order is not None and order.kind == "checkout" and orders_repo.has_recurring_items(session, order_id)


def _metadata_int(obj: dict[str, Any], key: str) -> int | None:
    raw = (obj.get("metadata") or {}).get(key)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _metadata_order_id(obj: dict[str, Any]) -> int | None:
    return _metadata_int(obj, "order_id")


def _event_created(stored: StoredEvent) -> int | None:
    created = stored.payload.get("created")
    return created if isinstance(created, int) and not isinstance(created, bool) else None


def _event_amount(obj: dict[str, Any]) -> int | None:
    """What the provider says was collected: amount_received once it succeeded, else amount."""
    for field in ("amount_received", "amount"):
        value = obj.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _locked_payment(session: Session, obj: dict[str, Any], *, provider: str, now: datetime) -> Payment | None:
    """The payment row for this intent, locked. If checkout created the intent but crashed
    before storing the row, it is created here from the event (metadata.order_id), with the
    amount the event reports; `_amount_mismatch` then compares it with the order.

    The same goes for an off-session charge (a renewal or usage invoice) whose worker died
    between charging and recording: its metadata names the order and the charge attempt, so
    the event is matched to both (the attempt records the intent id, and the next run of the
    renewal or invoice sees the payment instead of charging again)."""
    intent_id = str(obj.get("id", ""))
    attempt_id = _metadata_int(obj, "charge_attempt_id")
    attempt = payments_repo.get_attempt(session, attempt_id) if attempt_id is not None else None
    if attempt is not None and intent_id:
        payments_repo.record_attempt(
            session, attempt.id, order_id=attempt.order_id, provider_payment_id=intent_id, now=now
        )
    payment = payments_repo.lock_by_provider_id(session, provider, intent_id)
    if payment is not None:
        return payment
    order_id = _metadata_order_id(obj)
    order = orders_repo.get(session, order_id) if order_id is not None else None
    amount = _event_amount(obj)
    if amount is None and attempt is not None and order is not None and attempt.order_id == order.id:
        amount = attempt.amount_cents
    if order is None or not intent_id or amount is None:
        return None
    payments_repo.insert(
        session,
        order_id=order.id,
        provider=provider,
        provider_payment_id=intent_id,
        amount_cents=amount,
        currency=str(obj.get("currency") or order.currency).upper(),
        status="requires_action",
    )
    return payments_repo.lock_by_provider_id(session, provider, intent_id)


def _amount_mismatch(payment: Payment, order: orders_repo.Order, obj: dict[str, Any]) -> str | None:
    """Why this payment can't pay this order, or None. A succeeded intent only pays the order
    when the payment row, the event and the order all agree on amount and currency: an intent
    edited by hand in the dashboard, or one reused from another database, must not hand out
    keys for the wrong money."""
    event_amount = _event_amount(obj)
    event_currency = str(obj.get("currency") or payment.currency).upper()
    if payment.amount_cents != order.total_cents:
        return f"payment amount {payment.amount_cents} != order total {order.total_cents}"
    if event_amount is not None and event_amount != order.total_cents:
        return f"event amount {event_amount} != order total {order.total_cents}"
    if payment.currency.upper() != order.currency.upper() or event_currency != order.currency.upper():
        return f"currency {payment.currency}/{event_currency} != order currency {order.currency}"
    return None


def _flag_for_review(session: Session, *, payment: Payment, order_id: int, reason: str, detail: dict[str, Any]) -> str:
    """Record a payment a person must look at (audit row + error log), without failing the job:
    retrying would never change the answer. Returns the note kept on the webhook event."""
    audit.record(
        session,
        action="payment.needs_review",
        entity_type="payment",
        entity_id=payment.id,
        after={"reason": reason, "order_id": order_id, **detail},
    )
    log.error("payment.needs_review", payment_id=payment.id, order_id=order_id, reason=reason, **detail)
    return f"needs_review: {reason}"


OFF_SESSION_KINDS = frozenset({"renewal", "invoice"})


def _reported_status(session: Session, obj: dict[str, Any], reported: PaymentStatus, payment: Payment) -> PaymentStatus:
    """payment_intent.payment_failed for an off-session charge (a renewal or usage invoice)
    that only needs the customer to authenticate is requires_action, not failed: the intent
    can still be confirmed with its client_secret. An on-session checkout's failed 3DS is a
    failure as before (the customer is on the page and retries there).

    It is still a failure report, so it never moves anything backwards: a payment that already
    failed stays failed (no failed -> requires_action), and its order is never reopened
    (`_apply_intent_event` skips the order's retry arrow for a remapped event)."""
    if reported != "failed" or payment.status == "failed":
        return reported
    error = obj.get("last_payment_error") or {}
    if not isinstance(error, dict) or error.get("code") != "authentication_required":
        return reported
    order = orders_repo.get(session, payment.order_id)
    if order is None or order.kind not in OFF_SESSION_KINDS:
        return reported
    return "requires_action"


def _apply_intent_event(
    session: Session,
    obj: dict[str, Any],
    reported: PaymentStatus,
    *,
    stored: StoredEvent,
    provider: str,
    now: datetime,
    card: CardDetails | None = None,
) -> str | None:
    """Apply one intent event. Returns a note for the webhook event when it was flagged."""
    payment = _locked_payment(session, obj, provider=provider, now=now)
    if payment is None:
        log.warning("webhook.unknown_payment", intent_id=obj.get("id"))
        return None
    from_failure = reported == "failed"
    reported = _reported_status(session, obj, reported, payment)
    secret = obj.get("client_secret")
    if reported == "requires_action" and isinstance(secret, str) and secret:
        payments_repo.set_client_secret(session, payment.id, secret)  # 3DS for an off-session charge

    current: PaymentStatus = payment.status  # type: ignore[assignment]
    created = _event_created(stored)
    last_applied = payments_repo.latest_applied_event_created(
        session, stored.provider, payment.provider_payment_id, types=list(INTENT_EVENTS), exclude_id=stored.id
    )
    if not payment_state.accepts_event(current, reported, event_created=created, last_applied_created=last_applied):
        log.info(
            "payment.stale_event_ignored",
            payment_id=payment.id,
            status=current,
            reported=reported,
            event_created=created,
            last_applied_created=last_applied,
        )
        return None

    try:
        new_status = payment_state.next_status(current, reported)
    except payment_state.IllegalPaymentTransition as exc:
        return _flag_for_review(
            session,
            payment=payment,
            order_id=payment.order_id,
            reason="illegal_transition",
            detail={"from_status": exc.current, "reported": exc.event, "event_id": stored.event_id},
        )

    if new_status != current:
        error = obj.get("last_payment_error") or {}
        failure_code = (error.get("code") or error.get("decline_code")) if new_status == "failed" else None
        failure_message = error.get("message") if new_status == "failed" else None
        payments_repo.set_status(
            session, payment.id, new_status, now=now, failure_code=failure_code, failure_message=failure_message
        )
        audit.record(
            session,
            action=f"payment.{new_status}",
            entity_type="payment",
            entity_id=payment.id,
            before={"status": current},
            after={"status": new_status, "failure_code": failure_code, "event_created": created},
        )
        log.info("payment.status", payment_id=payment.id, from_status=current, to_status=new_status)
    else:
        log.info("payment.status_ignored", payment_id=payment.id, status=current, reported=reported)

    order = orders_repo.lock(session, payment.order_id)
    assert order is not None
    if new_status == "succeeded":
        mismatch = _amount_mismatch(payment, order, obj)
        if mismatch is not None:
            return _flag_for_review(
                session,
                payment=payment,
                order_id=order.id,
                reason="amount_mismatch",
                detail={"mismatch": mismatch, "event_id": stored.event_id},
            )
        if new_status != current:
            emit(session, "payment.succeeded", payment_id=payment.id, order_id=order.id)
        if order.status == "canceled":
            return _flag_for_review(
                session,
                payment=payment,
                order_id=order.id,
                reason="paid_after_cancel",
                detail={"event_id": stored.event_id},
            )
        if _saves_card(session, order.id):
            _save_card(session, obj, order=order, provider=provider, card=card)
        fulfilment.mark_order_paid(session, order, now=now, payment_id=payment.id)
    elif new_status == "failed":
        _move_order(session, order, "payment_failed", now=now)
        if order.kind == "invoice" and current == "processing":
            # A charge that came back processing failed later: dun as for a synchronous decline.
            from app.services import invoicing  # invoicing imports this module

            failed_payment = payments_repo.get(session, payment.id)
            assert failed_payment is not None
            invoicing.settle_failed_charge(session, failed_payment, now=now)
    elif new_status == "canceled":
        # The intent can never be paid now. A pending checkout is abandoned; a failed one stays
        # failed (the diagram has no failed -> canceled arrow) and simply can't retry. A
        # renewal or invoice order outlives its intents: the renewal job and the invoice
        # retries cancel an abandoned 3DS intent before charging again, on the same order.
        if order.status == "pending" and order.kind == "checkout":
            _move_order(session, order, "cancel", now=now)
    elif new_status in ("processing", "requires_action") and order.status == "failed" and not from_failure:
        # Only a genuine new attempt reopens a failed order; a payment_failed remapped to
        # requires_action (off-session authentication_required) never moves it back.
        _move_order(session, order, "retry", now=now)
    return None


def record_provider_status(
    session: Session, provider: str, payment: Payment, reported: PaymentStatus, *, now: datetime
) -> bool:
    """Apply a status read from the provider (get_payment_intent, or after cancel_payment_intent)
    to a payment row, as its webhook would: through the payment state machine, audited. For
    the off-session retry paths, which settle an earlier attempt before charging again. Only
    the payment row: the caller owns what happens to the order. In the caller's transaction.
    Returns whether this call moved the payment (False: its webhook got there first)."""
    locked = payments_repo.lock_by_provider_id(session, provider, payment.provider_payment_id)
    if locked is None:
        return False
    current: PaymentStatus = locked.status  # type: ignore[assignment]
    new_status = payment_state.next_status(current, reported)
    if new_status == current:
        return False
    failed = new_status == "failed"
    payments_repo.set_status(
        session,
        locked.id,
        new_status,
        now=now,
        failure_code=(locked.failure_code or "payment_failed") if failed else None,
        failure_message=locked.failure_message if failed else None,
    )
    audit.record(
        session,
        action=f"payment.{new_status}",
        entity_type="payment",
        entity_id=locked.id,
        before={"status": current},
        after={"status": new_status, "source": "provider_lookup"},
    )
    log.info("payment.status", payment_id=locked.id, from_status=current, to_status=new_status, source="lookup")
    return True


MAKE_DEFAULT_ATTEMPTS = 3


NOT_REUSABLE = "payment_method.not_reusable"
_UNREPORTED = object()


def _save_card(
    session: Session,
    obj: dict[str, Any],
    *,
    order: orders_repo.Order,
    provider: str,
    card: CardDetails | None,
    check_owner: bool = False,
) -> str | None:
    """Save the event's card for the order's user (once) and make it their default. Returns
    None when the card is saved (or already was), else why it can't be charged later:
    "payment_method.not_reusable" (attached to another customer or to none, or saved for
    another account), or "payment_method.missing".

    Only orders with recurring lines (or a free trial) get here, and the subscriptions track
    starts the subscription on "order.paid" with the user's default card. So the card the
    customer just entered at checkout must be that default, even when they already had one:
    otherwise the subscription, and the first charge after a trial, would go on an older card.
    Existing subscriptions keep their own payment_method_id and are not affected."""
    pm = _payment_method_id(obj)
    if pm is None:
        log.warning("payment_method.missing", order_id=order.id, object_id=obj.get("id"))
        return "payment_method.missing"
    if card is None or card.id != pm:
        # The job handler always fetches it first; a missing card means it was not fetched,
        # so fail and let the job retry rather than start a subscription with no card.
        raise RuntimeError(f"card details for {pm} were not fetched before processing")
    owner = getattr(card, "customer_id", _UNREPORTED)  # a provider that can't tell: unchecked
    customer = orders_repo.contact(session, order.user_id).stripe_customer_id
    if check_owner and owner is not _UNREPORTED and (owner is None or owner != customer):
        # Off-session charges only work on a card attached to the customer charged.
        log.warning(NOT_REUSABLE, order_id=order.id, payment_method=pm, reason="customer")
        return NOT_REUSABLE
    new_id = payments_repo.insert_payment_method(
        session,
        user_id=order.user_id,
        provider=provider,
        provider_payment_method_id=pm,
        brand=card.brand,
        last4=card.last4,
        exp_month=card.exp_month,
        exp_year=card.exp_year,
    )
    saved_id = new_id
    if saved_id is None:
        existing = payments_repo.find_payment_method(session, pm)
        if existing is None or existing.user_id != order.user_id:
            log.warning(NOT_REUSABLE, order_id=order.id, payment_method=pm, reason="other_account")
            return NOT_REUSABLE
        if existing.detached:
            payments_repo.reattach_payment_method(
                session,
                existing.id,
                user_id=order.user_id,
                brand=card.brand,
                last4=card.last4,
                exp_month=card.exp_month,
                exp_year=card.exp_year,
            )
        elif existing.is_default:
            log.info("payment_method.already_saved", order_id=order.id)
            return None
        saved_id = existing.id
    is_default = _make_default(session, user_id=order.user_id, payment_method_id=saved_id)
    audit.record(
        session,
        action="payment_method.saved" if new_id is not None else "payment_method.made_default",
        entity_type="payment_method",
        entity_id=saved_id,
        after={
            "user_id": order.user_id,
            "order_id": order.id,
            "brand": card.brand,
            "last4": card.last4,
            "is_default": is_default,
        },
    )
    log.info("payment_method.saved", order_id=order.id, payment_method_id=saved_id, is_default=is_default)
    return None


def _make_default(session: Session, *, user_id: int, payment_method_id: int) -> bool:
    """Another checkout's webhook making a card default for the same user at the same moment
    loses on the one-default index; retry in a fresh savepoint, which then sees its commit."""
    for attempt in range(MAKE_DEFAULT_ATTEMPTS):
        try:
            with session.begin_nested():
                return payments_repo.make_default(session, user_id=user_id, payment_method_id=payment_method_id)
        except IntegrityError:
            log.info("payment_method.default_race", user_id=user_id, attempt=attempt + 1)
    return False


def _apply_setup_succeeded(
    session: Session,
    obj: dict[str, Any],
    *,
    stored: StoredEvent,
    provider: str,
    card: CardDetails | None,
    now: datetime,
) -> str | None:
    """A free-trial checkout's SetupIntent succeeded: save the card and pay the $0 order."""
    order_id = _metadata_order_id(obj)
    order = orders_repo.lock(session, order_id) if order_id is not None else None
    if order is None:
        log.warning("webhook.setup_unknown_order", setup_intent_id=obj.get("id"))
        return None
    reason: str | None = None
    customer = obj.get("customer")
    if order.kind != "checkout" or order.total_cents != 0:
        reason = "setup_for_charged_order"  # only a $0 order may be paid by saving a card
    elif customer and customer != orders_repo.contact(session, order.user_id).stripe_customer_id:
        reason = "setup_customer_mismatch"
    elif order.status == "canceled":
        reason = "setup_after_cancel"
    elif _payment_method_id(obj) is None and order.status == "pending":
        # A trial with no card would reach its end with nothing to charge.
        reason = "setup_without_payment_method"
    if reason is not None:
        audit.record(
            session,
            action="order.needs_review",
            entity_type="order",
            entity_id=order.id,
            after={"reason": reason, "event_id": stored.event_id, "setup_intent_id": obj.get("id")},
        )
        log.error("order.needs_review", order_id=order.id, reason=reason)
        return f"needs_review: {reason}"
    not_saved = _save_card(session, obj, order=order, provider=provider, card=card, check_owner=True)
    if not_saved is not None:
        # No card we can charge at trial end: fail the setup instead of starting a trial that
        # can only end in dunning. The checkout's order shows `failed`; the customer starts
        # again with another card.
        _move_order(session, order, "payment_failed", now=now)
        audit.record(
            session,
            action="order.setup_failed",
            entity_type="order",
            entity_id=order.id,
            after={"reason": not_saved, "event_id": stored.event_id, "setup_intent_id": obj.get("id")},
        )
        log.error("checkout.setup_failed", order_id=order.id, reason=not_saved)
        return f"setup_failed: {not_saved}"
    fulfilment.mark_order_paid(session, order, now=now, payment_id=None)
    return None


def _move_order(session: Session, order: orders_repo.Order, event: order_state.OrderEvent, *, now: datetime) -> None:
    current: order_state.OrderStatus = order.status  # type: ignore[assignment]
    new_status = order_state.next_status(current, event)
    if new_status == current:
        return
    orders_repo.set_status(session, order.id, new_status, paid_at=order.paid_at, now=now)
    audit.record(
        session,
        action=f"order.{new_status}",
        entity_type="order",
        entity_id=order.id,
        before={"status": current},
        after={"status": new_status},
    )
    log.info("order.status", order_id=order.id, from_status=current, to_status=new_status)


def _apply_charge_refunded(session: Session, charge: dict[str, Any], *, provider: str, now: datetime) -> str | None:
    """charge.refunded: reconcile every refund the charge lists (refunds made in the dashboard
    get rows of their own; ours are settled once). Newer API versions leave the list out of
    the charge; then the refund.* events carry each refund, and this one is only noted."""
    listed = (charge.get("refunds") or {}).get("data")
    if not isinstance(listed, list):
        _note_refund(session, charge, provider=provider)
        return None
    intent_id = charge.get("payment_intent")
    intent = intent_id.get("id") if isinstance(intent_id, dict) else intent_id
    notes = [
        refunds.reconcile(session, r, provider=provider, intent_id=str(intent) if intent else None, now=now)
        for r in listed
        if isinstance(r, dict)
    ]
    found = [n for n in notes if n]
    return "; ".join(found) if found else None


def _note_refund(session: Session, charge: dict[str, Any], *, provider: str) -> None:
    """A charge.refunded without its refund list: payments have no refunded status, so only
    record that the provider reported a refund, visible in the audit trail."""
    intent_id = charge.get("payment_intent")
    payment = payments_repo.lock_by_provider_id(session, provider, str(intent_id)) if intent_id else None
    if payment is None:
        log.warning("webhook.refund_unknown_payment", intent_id=intent_id)
        return
    audit.record(
        session,
        action="payment.refund_reported",
        entity_type="payment",
        entity_id=payment.id,
        after={"amount_refunded_cents": charge.get("amount_refunded"), "charge_id": charge.get("id")},
    )


# --- dev: simulated provider events (FakeProvider only) -----------------------------------

FakeAction = Literal["succeed", "fail", "setup_succeed"]


def fake_card(user_id: int) -> str:
    """A FakeProvider card of this user's own (charges like pm_card_visa): card ids are unique
    across accounts, so a shared "pm_card_visa" would be refused as another account's card the
    second time someone uses the demo."""
    return f"pm_card_visa_u{user_id}"


def fake_event_for_order(
    session: Session, provider: FakeProvider, *, user_id: int, number: str, action: FakeAction
) -> tuple[str, dict[str, Any]]:
    """The event the provider would send once the customer completed (or failed) the payment
    of their order `number` in the browser: (event type, its data.object). Updates the
    FakeProvider's own view of the intent to match. Reads only (commits its snapshot)."""
    order = orders_repo.find_for_user(session, number, user_id)
    if order is None:
        raise NotFound("order")
    customer = orders_repo.contact(session, user_id).stripe_customer_id
    metadata = {"order_id": str(order.id), "order_number": order.number}
    if action == "setup_succeed":
        setup_id = orders_repo.setup_intent_id(session, order.id)
        session.commit()
        if setup_id is None:
            raise Conflict("no_setup_intent", "This order has no SetupIntent to confirm")
        provider.confirm_setup_intent(setup_id, fake_card(user_id))
        obj: dict[str, Any] = {
            "id": setup_id,
            "object": "setup_intent",
            "status": "succeeded",
            "customer": customer,
            "payment_method": fake_card(user_id),
            "metadata": metadata,
        }
        return SETUP_SUCCEEDED, obj
    payment = payments_repo.latest_for_order(session, order.id)
    session.commit()
    if payment is None:
        raise Conflict("no_payment_intent", "This order has no payment to complete")
    obj = {
        "id": payment.provider_payment_id,
        "object": "payment_intent",
        "amount": payment.amount_cents,
        "currency": payment.currency.lower(),
        "customer": customer,
        "metadata": metadata,
    }
    known = provider.has_intent(payment.provider_payment_id)
    if action == "succeed":
        if known:
            provider.set_intent_status(payment.provider_payment_id, "succeeded")
        return "payment_intent.succeeded", {
            **obj,
            "status": "succeeded",
            "amount_received": payment.amount_cents,
            "payment_method": fake_card(user_id),
        }
    if known:
        provider.set_intent_status(payment.provider_payment_id, "requires_payment_method")
    return "payment_intent.payment_failed", {
        **obj,
        "status": "requires_payment_method",
        "last_payment_error": {"code": "card_declined", "message": "Your card was declined."},
    }
