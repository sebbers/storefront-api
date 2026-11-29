"""Provider webhooks: receive in the request, process in the worker.

`receive` (POST /webhooks/stripe) stores the verified event in webhook_events with
ON CONFLICT (provider, event_id) DO NOTHING and, in the same transaction, enqueues a
`process_webhook` job deduped on the event id. A redelivered event inserts nothing and
enqueues nothing (C1). Nothing is processed inline: the provider gets its 200 fast.

`process` (the job) locks the stored event; if it is already processed it stops (C1 again,
for a job that runs twice). Otherwise it locks the payment, applies the payment and order
state machines (stale or duplicate transitions are ignored: C8) and, on success, fulfils the
order, all in the job's one transaction. Then it marks the event processed.
"""

from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.domain import order_state, payment_state
from app.domain.payment_state import PaymentStatus
from app.events import emit
from app.jobs.queue import enqueue
from app.payments.provider import WebhookEvent
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.repositories.payments import Payment, StoredEvent
from app.services import fulfilment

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


def process(session: Session, webhook_event_id: int, *, payment_provider: str, now: datetime) -> None:
    """Handle one stored event in the caller's transaction (the job's)."""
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
        )
    elif stored.type == "charge.refunded":
        _note_refund(session, obj, provider=payment_provider)
    else:
        log.info("webhook.ignored_type", type=stored.type)
    payments_repo.mark_event_processed(session, webhook_event_id, now=now, note=note)


def _metadata_order_id(obj: dict[str, Any]) -> int | None:
    raw = (obj.get("metadata") or {}).get("order_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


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


def _locked_payment(session: Session, obj: dict[str, Any], *, provider: str) -> Payment | None:
    """The payment row for this intent, locked. If checkout created the intent but crashed
    before storing the row, it is created here from the event (metadata.order_id), with the
    amount the event reports; `_amount_mismatch` then compares it with the order."""
    intent_id = str(obj.get("id", ""))
    payment = payments_repo.lock_by_provider_id(session, provider, intent_id)
    if payment is not None:
        return payment
    order_id = _metadata_order_id(obj)
    order = orders_repo.get(session, order_id) if order_id is not None else None
    amount = _event_amount(obj)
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


def _apply_intent_event(
    session: Session,
    obj: dict[str, Any],
    reported: PaymentStatus,
    *,
    stored: StoredEvent,
    provider: str,
    now: datetime,
) -> str | None:
    """Apply one intent event. Returns a note for the webhook event when it was flagged."""
    payment = _locked_payment(session, obj, provider=provider)
    if payment is None:
        log.warning("webhook.unknown_payment", intent_id=obj.get("id"))
        return None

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
        fulfilment.mark_order_paid(session, order, now=now, payment_id=payment.id)
    elif new_status == "failed":
        _move_order(session, order, "payment_failed", now=now)
    elif new_status == "canceled":
        # The intent can never be paid now. A pending order is abandoned; a failed one stays
        # failed (the diagram has no failed -> canceled arrow) and simply can't retry.
        if order.status == "pending":
            _move_order(session, order, "cancel", now=now)
    elif new_status in ("processing", "requires_action") and order.status == "failed":
        _move_order(session, order, "retry", now=now)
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


def _note_refund(session: Session, charge: dict[str, Any], *, provider: str) -> None:
    """charge.refunded: payments have no refunded status, so the payment row is unchanged; the
    refunds track owns refund rows and the order's refund transitions. Here we only record that
    the provider reported a refund, so it is visible in the audit trail."""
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
