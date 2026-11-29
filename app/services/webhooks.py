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
from app.repositories.payments import Payment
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
    if stored.type in INTENT_EVENTS:
        _apply_intent_event(session, obj, INTENT_EVENTS[stored.type], provider=payment_provider, now=now)
    elif stored.type == "charge.refunded":
        _note_refund(session, obj, provider=payment_provider)
    else:
        log.info("webhook.ignored_type", type=stored.type)
    payments_repo.mark_event_processed(session, webhook_event_id, now=now)


def _metadata_order_id(obj: dict[str, Any]) -> int | None:
    raw = (obj.get("metadata") or {}).get("order_id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _locked_payment(session: Session, obj: dict[str, Any], *, provider: str) -> Payment | None:
    """The payment row for this intent, locked. If checkout created the intent but crashed
    before storing the row, it is created here from the event (metadata.order_id)."""
    intent_id = str(obj.get("id", ""))
    payment = payments_repo.lock_by_provider_id(session, provider, intent_id)
    if payment is not None:
        return payment
    order_id = _metadata_order_id(obj)
    order = orders_repo.get(session, order_id) if order_id is not None else None
    if order is None or not intent_id or int(obj.get("amount") or 0) <= 0:
        return None
    payments_repo.insert(
        session,
        order_id=order.id,
        provider=provider,
        provider_payment_id=intent_id,
        amount_cents=int(obj["amount"]),
        currency=str(obj.get("currency", order.currency)).upper(),
        status="requires_action",
    )
    return payments_repo.lock_by_provider_id(session, provider, intent_id)


def _apply_intent_event(
    session: Session, obj: dict[str, Any], reported: PaymentStatus, *, provider: str, now: datetime
) -> None:
    payment = _locked_payment(session, obj, provider=provider)
    if payment is None:
        log.warning("webhook.unknown_payment", intent_id=obj.get("id"))
        return

    current: PaymentStatus = payment.status  # type: ignore[assignment]
    new_status = payment_state.next_status(current, reported)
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
            after={"status": new_status, "failure_code": failure_code},
        )
        log.info("payment.status", payment_id=payment.id, from_status=current, to_status=new_status)
    else:
        log.info("payment.status_ignored", payment_id=payment.id, status=current, reported=reported)

    order = orders_repo.lock(session, payment.order_id)
    assert order is not None
    if new_status == "succeeded":
        if new_status != current:
            emit(session, "payment.succeeded", payment_id=payment.id, order_id=order.id)
        fulfilment.mark_order_paid(session, order, now=now, payment_id=payment.id)
    elif new_status == "failed":
        _move_order(session, order, "payment_failed", now=now)
    elif new_status in ("processing", "requires_action") and order.status == "failed":
        _move_order(session, order, "retry", now=now)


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
