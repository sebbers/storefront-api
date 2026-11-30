"""Refunds (SPEC "Core flows: Refunds", C4).

POST /admin/orders/{order_id}/refunds, in order:

1. Idempotency: `idempotency.begin`, scoped to the admin. A completed key replays; a retry
   after a failure past step 2 resumes at step 3 with the same refund row.
2. Transaction 1: lock the payment row (SELECT ... FOR UPDATE), sum its non-failed refunds,
   reject an amount beyond what is left (422 refund_exceeds_remaining), insert a pending
   refund, checkpoint its id on the idempotency key. COMMIT. Two admins refunding at once
   queue on the payment lock, and the second one sees the first one's pending refund (C4).
3. Outside any transaction: provider.refund with idempotency key "refund:<refund_id>", so a
   retried call never refunds twice. A transient provider error (network, rate limit) leaves
   the refund pending and the key resumable: retry with the same Idempotency-Key. Any other
   provider error fails the refund, which frees its amount again.
4. Transaction 2 (`settle`): record the outcome. On success, apply the order transition
   (partially_refunded / refunded), revoke the order's license keys on a full refund, audit,
   emit "refund.succeeded" and "order.refunded", and enqueue the refund email.

Provider webhooks (charge.refunded, charge.refund.updated, refund.*) go through `reconcile`:
a refund made in the provider's dashboard gets a row of its own, a pending one is settled,
and one we already settled is left alone, so a webhook after our own API call changes
nothing. Everything after step 2 is idempotent, keyed on the refund row's status, which
normally leaves `pending` once, under its row lock. Two late outcomes are real money
movements, not duplicates, and are never dropped:

- failed -> succeeded (we recorded a failure, the provider made the refund anyway): the refund
  becomes succeeded and the order transitions, key revocation, events and email all run, and
  it is flagged refund.needs_review (with an over_payment note if that now exceeds the payment).
- succeeded -> failed (the refund bounced later, e.g. a closed card): the refund stays
  succeeded in our books, its failure_message records the provider's reason, and it is
  flagged refund.needs_review for a person to follow up with the customer.

Recovery (`retry_stale_pending`, a periodic job): a pending refund left by a transient error
and never retried is retried with its own provider key while the provider still honours it;
an older one is flagged refund.needs_review (it stays pending: its amount stays reserved).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.auth.deps import actor_id
from app.auth.sessions import CurrentUser
from app.config import get_settings
from app.domain import order_state
from app.emails import enqueue_email
from app.errors import AppError, Conflict, NotFound
from app.events import emit
from app.payments.provider import PaymentProvider, ProviderError
from app.repositories import license_keys as keys_repo
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.repositories import refunds as refunds_repo
from app.repositories.orders import Order
from app.repositories.payments import Payment
from app.repositories.refunds import Refund
from app.services import idempotency

log = structlog.get_logger()

ENDPOINT = "POST /admin/orders/{order_id}/refunds"
MAX_REASON_LENGTH = 500

# Provider errors after which the refund may or may not exist at the provider: keep it
# pending and let a retry with the same key (the same provider idempotency key) find out.
TRANSIENT_PROVIDER_ERRORS = frozenset(
    {
        "APIConnectionError",
        "api_connection_error",
        "APIError",
        "api_error",
        "RateLimitError",
        "rate_limit",
        "lock_timeout",
        "Timeout",
        # Stripe's idempotency errors: another request with the same key is still running
        # (idempotency_key_in_use), or the key was reused with other parameters. Either way a
        # refund may exist under that key, so failing ours would free money already sent back.
        "IdempotencyError",
        "idempotency_error",
        "idempotency_key_in_use",
    }
)

# A pending refund this old with no answer is retried by the `refunds_retry_pending` job with
# its own provider key (refund:<id>), which the provider honours for 24 hours. Past that a
# retry could refund twice, so an older one is flagged for review instead.
RETRY_PENDING_AFTER = timedelta(minutes=5)
PROVIDER_KEY_TTL = timedelta(hours=23)  # a margin inside the provider's 24 hours
STALE_BATCH = 50

RefundStatus = Literal["pending", "succeeded", "failed"]
_PROVIDER_STATUS: dict[str, RefundStatus] = {
    "pending": "pending",
    "requires_action": "pending",
    "succeeded": "succeeded",
    "failed": "failed",
    "canceled": "failed",
}


@dataclass(frozen=True)
class RefundRequestResult:
    status_code: int
    body: dict[str, Any]  # the RefundOut fields, as stored on the idempotency key
    replayed: bool = False


@dataclass(frozen=True)
class OrderRefunds:
    order: Order
    payment: Payment | None
    refunds: list[Refund]
    refunded_cents: int  # succeeded
    pending_cents: int
    remaining_cents: int  # what can still be refunded


def provider_refund_key(refund_id: int) -> str:
    return f"refund:{refund_id}"


# --- the admin flow ------------------------------------------------------------------------


def create_refund(
    session: Session,
    provider: PaymentProvider,
    admin: CurrentUser,
    *,
    order_id: int,
    amount_cents: int,
    reason: str,
    idempotency_key: str | None,
    now: datetime,
) -> RefundRequestResult:
    key = idempotency.validate_key(idempotency_key)
    if amount_cents <= 0:
        raise AppError("invalid_amount", "The refund amount must be at least 1 cent", field="amount_cents", status=422)
    reason = reason.strip()[:MAX_REASON_LENGTH]
    actor = actor_id(admin)
    begun = idempotency.begin(
        session,
        scope=f"admin:{admin.id}",
        user_id=actor,
        endpoint=ENDPOINT,
        key=key,
        req_hash=idempotency.request_hash({"order_id": order_id, "amount_cents": amount_cents, "reason": reason}),
        now=now,
    )
    if isinstance(begun, idempotency.Replay):
        return RefundRequestResult(begun.status_code, begun.body, replayed=True)

    try:
        if begun.checkpoint and begun.checkpoint.get("refund_id"):
            refund = refunds_repo.get(session, int(begun.checkpoint["refund_id"]))
            assert refund is not None
            log.info("refund.resumed", refund_id=refund.id, status=refund.status)
        else:
            refund = _reserve(
                session,
                order_id=order_id,
                amount_cents=amount_cents,
                reason=reason,
                actor=actor,
                started=begun,
                now=now,
            )
        if refund.status == "pending":
            refund = _call_provider(session, provider, refund, actor=actor, now=now)
        if refund.status == "failed":
            raise AppError("refund_failed", refund.failure_message or "The provider refused the refund", status=502)
        body = refund_body(session, refund)
        if not idempotency.complete(session, begun, 201, body):
            log.warning("refund.lease_lost", refund_id=refund.id)
            raise Conflict("request_in_progress", "A request with this Idempotency-Key is still in progress")
        session.commit()
        return RefundRequestResult(201, body)
    except BaseException:
        idempotency.abandon(session, begun)
        raise


def _reserve(
    session: Session,
    *,
    order_id: int,
    amount_cents: int,
    reason: str,
    actor: int | None,
    started: idempotency.Started,
    now: datetime,
) -> Refund:
    """Transaction 1: under the payment's row lock, check what is left and insert the pending
    refund. Commits."""
    found = payments_repo.succeeded_for_order(session, order_id)
    if found is None:
        if orders_repo.get(session, order_id) is None:
            raise NotFound("order")
        raise Conflict("order_not_refundable", "Nothing was charged for this order, so there is nothing to refund")
    payment = payments_repo.lock(session, found.id)
    assert payment is not None
    order = orders_repo.get(session, order_id)
    assert order is not None
    if order.status not in ("paid", "partially_refunded", "refunded"):
        raise Conflict("order_not_refundable", f"A {order.status} order can't be refunded")
    remaining = payment.amount_cents - refunds_repo.committed_cents(session, payment.id)
    if amount_cents > remaining:
        raise AppError(
            "refund_exceeds_remaining",
            f"Only {remaining} cents of this payment can still be refunded",
            field="amount_cents",
            status=422,
        )
    refund = refunds_repo.insert(
        session, payment_id=payment.id, amount_cents=amount_cents, reason=reason, created_by=actor, now=now
    )
    audit.record(
        session,
        action="refund.requested",
        entity_type="refund",
        entity_id=refund.id,
        actor_id=actor,
        after={
            "order_id": order.id,
            "payment_id": payment.id,
            "amount_cents": amount_cents,
            "reason": reason,
            "remaining_before_cents": remaining,
        },
    )
    idempotency.save_checkpoint(session, started, {"refund_id": refund.id}, now=now)
    session.commit()
    log.info("refund.requested", refund_id=refund.id, order_id=order.id, amount_cents=amount_cents)
    return refund


def _call_provider(
    session: Session, provider: PaymentProvider, refund: Refund, *, actor: int | None, now: datetime
) -> Refund:
    """Step 3 and 4: the provider call (no transaction open), then `settle`."""
    payment = payments_repo.get(session, refund.payment_id)
    assert payment is not None
    session.commit()  # nothing held while the provider is called
    try:
        result = provider.refund(
            payment_id=payment.provider_payment_id,
            amount_cents=refund.amount_cents,
            idempotency_key=provider_refund_key(refund.id),
            metadata={"refund_id": str(refund.id)},  # its webhooks can beat our transaction 2
        )
    except ProviderError as exc:
        log.warning("refund.provider_error", refund_id=refund.id, code=exc.code)
        if exc.code in TRANSIENT_PROVIDER_ERRORS:
            raise AppError(
                "payment_provider_error",
                "The payment provider couldn't be reached: retry with the same Idempotency-Key",
                status=502,
            ) from exc
        settled = settle(
            session,
            refund_id=refund.id,
            status="failed",
            provider_refund_id=None,
            failure_message=f"{exc.code}: {exc.message}",
            actor=actor,
            now=now,
        )
        session.commit()
        return settled
    settled = settle(
        session, refund_id=refund.id, status=result.status, provider_refund_id=result.id, actor=actor, now=now
    )
    session.commit()
    return settled


# --- settling a refund (our API call or a webhook) -----------------------------------------


def settle(
    session: Session,
    *,
    refund_id: int,
    status: RefundStatus,
    provider_refund_id: str | None,
    actor: int | None,
    now: datetime,
    failure_message: str | None = None,
) -> Refund:
    """Record the provider's outcome for a refund, in the caller's transaction. Idempotent: a
    repeated outcome changes nothing; a contradicting late one is handled (module docstring)."""
    refund, _note = settle_with_note(
        session,
        refund_id=refund_id,
        status=status,
        provider_refund_id=provider_refund_id,
        actor=actor,
        now=now,
        failure_message=failure_message,
    )
    return refund


def settle_with_note(
    session: Session,
    *,
    refund_id: int,
    status: RefundStatus,
    provider_refund_id: str | None,
    actor: int | None,
    now: datetime,
    failure_message: str | None = None,
) -> tuple[Refund, str | None]:
    """`settle`, plus a note for the webhook event when the outcome needs a person."""
    current = refunds_repo.get(session, refund_id)
    if current is None:
        raise LookupError(f"refund {refund_id} not found")
    payment = payments_repo.lock(session, current.payment_id)  # same lock order as checkout: payment first
    refund = refunds_repo.lock(session, refund_id)
    assert payment is not None and refund is not None

    if provider_refund_id and refund.provider_refund_id is None:
        other = refunds_repo.lock_by_provider_id(session, provider_refund_id)
        if other is not None and other.id != refund.id:
            # A webhook got here first and, unable to match it to us, recorded the provider's
            # refund as a row of its own. That row carries the money; this one is retired.
            log.warning("refund.duplicate_of_provider_row", refund_id=refund.id, other_id=other.id)
            status, provider_refund_id = "failed", None
            failure_message = f"recorded as refund {other.id} from the provider's webhook"

    if refund.status == "failed" and status == "succeeded":
        return _succeeded_after_failure(
            session, refund, payment, provider_refund_id=provider_refund_id, actor=actor, now=now
        )
    if refund.status == "succeeded" and status == "failed":
        return refund_failed_after_success(session, refund, reason=failure_message, now=now)
    if refund.status != "pending":
        if refund.status != status:
            log.warning("refund.late_outcome_ignored", refund_id=refund.id, status=refund.status, reported=status)
        return refund, None
    if status == "pending":
        if provider_refund_id and refund.provider_refund_id is None:
            refund = refunds_repo.set_result(
                session,
                refund.id,
                status="pending",
                provider_refund_id=provider_refund_id,
                failure_message=refund.failure_message,
                now=now,
            )
        return refund, None

    updated = refunds_repo.set_result(
        session,
        refund.id,
        status=status,
        provider_refund_id=provider_refund_id,
        failure_message=failure_message if status == "failed" else None,
        now=now,
    )
    audit.record(
        session,
        action=f"refund.{status}",
        entity_type="refund",
        entity_id=refund.id,
        actor_id=actor,
        before={"status": "pending"},
        after={
            "status": status,
            "provider_refund_id": updated.provider_refund_id,
            "amount_cents": updated.amount_cents,
            "failure_message": updated.failure_message,
        },
    )
    log.info("refund.status", refund_id=refund.id, status=status)
    if status == "succeeded":
        _apply_to_order(session, updated, payment, actor=actor, now=now)
    return updated, None


def _needs_review(session: Session, refund: Refund, *, reason: str, detail: dict[str, Any]) -> str:
    audit.record(
        session,
        action="refund.needs_review",
        entity_type="refund",
        entity_id=refund.id,
        after={"reason": reason, "payment_id": refund.payment_id, "amount_cents": refund.amount_cents, **detail},
    )
    log.error("refund.needs_review", refund_id=refund.id, reason=reason, **detail)
    return f"needs_review: refund {refund.id} {reason}"


def _succeeded_after_failure(
    session: Session,
    refund: Refund,
    payment: Payment,
    *,
    provider_refund_id: str | None,
    actor: int | None,
    now: datetime,
) -> tuple[Refund, str | None]:
    """We recorded a failure (a provider error we took as final), but the provider made the
    refund: the money went back, so the books must say so. Locks already held by the caller."""
    updated = refunds_repo.set_result(
        session,
        refund.id,
        status="succeeded",
        provider_refund_id=provider_refund_id,
        failure_message=None,
        now=now,
    )
    audit.record(
        session,
        action="refund.succeeded",
        entity_type="refund",
        entity_id=refund.id,
        actor_id=actor,
        before={"status": "failed", "failure_message": refund.failure_message},
        after={
            "status": "succeeded",
            "provider_refund_id": updated.provider_refund_id,
            "amount_cents": updated.amount_cents,
        },
    )
    committed = refunds_repo.committed_cents(session, payment.id)
    detail: dict[str, Any] = {"earlier_failure": refund.failure_message, "provider_refund_id": provider_refund_id}
    reason = "succeeded_after_failed"
    if committed > payment.amount_cents:
        reason = "succeeded_after_failed_over_payment"
        detail |= {"committed_cents": committed, "payment_amount_cents": payment.amount_cents}
    note = _needs_review(session, updated, reason=reason, detail=detail)
    _apply_to_order(session, updated, payment, actor=actor, now=now)
    return updated, note


def refund_failed_after_success(
    session: Session, refund: Refund, *, reason: str | None, now: datetime
) -> tuple[Refund, str | None]:
    """The provider reports a refund we recorded as succeeded has failed after all (e.g. the
    card was closed): the customer never got the money. Keep the books as they are (reversing
    the order transitions and key revocation is a person's call) but record the reason on the
    refund and flag it, once."""
    marker = f"provider reported failed after success: {reason or 'no reason given'}"
    if refund.failure_message == marker:
        return refund, f"needs_review: refund {refund.id} failed_after_succeeded"
    updated = refunds_repo.set_note(session, refund.id, note=marker, now=now)
    note = _needs_review(session, updated, reason="failed_after_succeeded", detail={"failure_reason": reason})
    return updated, note


def _apply_to_order(session: Session, refund: Refund, payment: Payment, *, actor: int | None, now: datetime) -> None:
    order = orders_repo.lock(session, payment.order_id)
    assert order is not None
    refunded = refunds_repo.succeeded_cents(session, payment.id)
    fully = refunded >= payment.amount_cents
    current: order_state.OrderStatus = order.status  # type: ignore[assignment]
    try:
        new_status = order_state.next_status(current, "full_refund" if fully else "partial_refund")
    except order_state.IllegalOrderTransition:
        # Money went back on an order we never saw paid: keep the refund, flag the order.
        audit.record(
            session,
            action="order.needs_review",
            entity_type="order",
            entity_id=order.id,
            after={"reason": "refund_on_unpaid_order", "refund_id": refund.id, "status": order.status},
        )
        log.error("order.needs_review", order_id=order.id, reason="refund_on_unpaid_order")
        new_status = current
    if new_status != current:
        orders_repo.set_status(session, order.id, new_status, paid_at=order.paid_at, now=now)
        audit.record(
            session,
            action=f"order.{new_status}",
            entity_type="order",
            entity_id=order.id,
            actor_id=actor,
            before={"status": current},
            after={"status": new_status, "refund_id": refund.id, "refunded_cents": refunded},
        )
        log.info("order.status", order_id=order.id, from_status=current, to_status=new_status)
    if fully and new_status == "refunded":
        revoked = keys_repo.revoke_for_order(session, order.id, now=now)
        if revoked:
            audit.record(
                session,
                action="license_keys.revoked",
                entity_type="order",
                entity_id=order.id,
                actor_id=actor,
                after={"count": revoked, "refund_id": refund.id},
            )

    emit(
        session,
        "refund.succeeded",
        refund_id=refund.id,
        payment_id=payment.id,
        order_id=order.id,
        amount_cents=refund.amount_cents,
    )
    emit(session, "order.refunded", order_id=order.id, fully=fully)
    contact = orders_repo.contact(session, order.user_id)
    enqueue_email(
        session,
        to=contact.email,
        template="refund",
        context={
            "order_number": order.number,
            "customer_name": contact.name,
            "currency": payment.currency,
            "amount_cents": refund.amount_cents,
            "refunded_total_cents": refunded,
            "fully": fully,
            "order_url": f"{get_settings().app_url}/account/orders/{order.number}",
        },
        dedupe_key=f"refund:{refund.id}",
    )


# --- provider webhooks ----------------------------------------------------------------------


def _int_metadata(obj: dict[str, Any], name: str) -> int | None:
    raw = (obj.get("metadata") or {}).get(name)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _object_id(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and value else None


def reconcile(
    session: Session, refund_obj: dict[str, Any], *, provider: str, intent_id: str | None, now: datetime
) -> str | None:
    """Apply one provider refund object (from charge.refunded's list, or a refund.* event) in
    the caller's transaction. Returns a note for the webhook event when it was flagged."""
    re_id = _object_id(refund_obj.get("id"))
    amount = refund_obj.get("amount")
    status = _PROVIDER_STATUS.get(str(refund_obj.get("status")))
    intent = _object_id(refund_obj.get("payment_intent")) or intent_id
    if re_id is None or not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0 or status is None:
        log.warning("webhook.refund_unreadable", refund=refund_obj.get("id"))
        return None
    payment = payments_repo.lock_by_provider_id(session, provider, intent) if intent else None
    if payment is None:
        log.warning("webhook.refund_unknown_payment", intent_id=intent, refund_id=re_id)
        return None

    refund = refunds_repo.lock_by_provider_id(session, re_id)
    if refund is None:
        ours_id = _int_metadata(refund_obj, "refund_id")
        ours = refunds_repo.lock(session, ours_id) if ours_id is not None else None
        if ours is not None and ours.payment_id == payment.id and ours.provider_refund_id in (None, re_id):
            refund = ours  # ours, and its webhook beat our own transaction 2
    note: str | None = None
    if refund is None:
        if status == "failed":
            log.info("webhook.refund_failed_unknown", refund_id=re_id)
            return None  # a failed refund we never knew about moved no money
        reason = str(refund_obj.get("reason") or "").strip()
        refund = refunds_repo.insert(
            session,
            payment_id=payment.id,
            amount_cents=amount,
            reason=f"Refunded at the provider ({reason})" if reason else "Refunded at the provider",
            created_by=None,
            now=now,
            provider_refund_id=re_id,
        )
        committed = refunds_repo.committed_cents(session, payment.id)
        audit.record(
            session,
            action="refund.recorded_from_provider",
            entity_type="refund",
            entity_id=refund.id,
            after={"provider_refund_id": re_id, "amount_cents": amount, "payment_id": payment.id},
        )
        if committed > payment.amount_cents:
            note = f"needs_review: refunds {committed} exceed payment {payment.amount_cents}"
            log.error("refund.over_payment", payment_id=payment.id, committed=committed)
    elif refund.amount_cents != amount:
        note = f"needs_review: provider refund {amount} != ours {refund.amount_cents}"
        audit.record(
            session,
            action="refund.needs_review",
            entity_type="refund",
            entity_id=refund.id,
            after={"reason": "amount_mismatch", "provider_amount_cents": amount, "amount_cents": refund.amount_cents},
        )
    failure = refund_obj.get("failure_reason")
    _settled, settle_note = settle_with_note(
        session,
        refund_id=refund.id,
        status=status,
        provider_refund_id=re_id,
        actor=None,
        now=now,
        failure_message=str(failure) if failure else "failed at the provider",
    )
    notes = [n for n in (note, settle_note) if n]
    return "; ".join(notes) if notes else None


# --- recovering refunds nobody finished ----------------------------------------------------------


@dataclass(frozen=True)
class StaleSweep:
    retried: int = 0
    still_pending: int = 0
    flagged: int = 0


def retry_stale_pending(session: Session, provider: PaymentProvider, *, now: datetime) -> StaleSweep:
    """The `refunds_retry_pending` job. A pending refund older than RETRY_PENDING_AFTER that has
    no provider id never got an answer (a transient error the admin didn't retry): call the
    provider again with its own key, which returns the refund it already made, if any, rather
    than making another. Past PROVIDER_KEY_TTL the key may be forgotten, so the refund is
    flagged instead. One with a provider id is waiting for its webhook; flagged when that
    never comes. Commits per refund."""
    candidates = refunds_repo.stale_pending(session, before=now - RETRY_PENDING_AFTER, limit=STALE_BATCH)
    session.commit()
    retried = still_pending = flagged = 0
    for candidate in candidates:
        age = now - candidate.created_at
        if candidate.provider_refund_id is None and age < PROVIDER_KEY_TTL:
            refund = refunds_repo.get(session, candidate.id)
            if refund is None or refund.status != "pending":
                session.commit()
                continue
            log.info("refund.retry_stale", refund_id=refund.id, age_seconds=int(age.total_seconds()))
            try:
                outcome = _call_provider(session, provider, refund, actor=None, now=now)
            except AppError:
                session.rollback()
                still_pending += 1
                continue
            retried += 1
            if outcome.status == "pending":
                still_pending += 1
            continue
        if age < PROVIDER_KEY_TTL:
            continue  # the provider has it; its webhook will settle it
        refunds_repo.lock(session, candidate.id)
        refund = refunds_repo.get(session, candidate.id)
        if refund is None or refund.status != "pending" or refund.failure_message is not None:
            session.commit()
            continue
        reason = "stale_pending_no_answer" if refund.provider_refund_id is None else "stale_pending_no_webhook"
        refunds_repo.set_note(session, refund.id, note=f"needs_review: {reason}", now=now)
        _needs_review(
            session,
            refund,
            reason=reason,
            detail={"age_hours": int(age.total_seconds() // 3600), "provider_refund_id": refund.provider_refund_id},
        )
        session.commit()
        flagged += 1
    return StaleSweep(retried=retried, still_pending=still_pending, flagged=flagged)


# --- reads -------------------------------------------------------------------------------------


def refund_body(session: Session, refund: Refund) -> dict[str, Any]:
    payment = payments_repo.get(session, refund.payment_id)
    assert payment is not None
    return {
        "id": refund.id,
        "order_id": payment.order_id,
        "payment_id": refund.payment_id,
        "amount_cents": refund.amount_cents,
        "currency": payment.currency,
        "reason": refund.reason,
        "status": refund.status,
        "provider_refund_id": refund.provider_refund_id,
        "failure_message": refund.failure_message,
        "created_by": refund.created_by,
        "created_at": refund.created_at.isoformat(),
        "updated_at": refund.updated_at.isoformat(),
    }


def list_refunds(session: Session, order_id: int) -> OrderRefunds:
    order = orders_repo.get(session, order_id)
    if order is None:
        raise NotFound("order")
    payment = payments_repo.succeeded_for_order(session, order_id)
    refunds = refunds_repo.for_order(session, order_id)
    if payment is None:
        return OrderRefunds(order, None, refunds, 0, 0, 0)
    succeeded = sum(r.amount_cents for r in refunds if r.payment_id == payment.id and r.status == "succeeded")
    pending = sum(r.amount_cents for r in refunds if r.payment_id == payment.id and r.status == "pending")
    return OrderRefunds(order, payment, refunds, succeeded, pending, payment.amount_cents - succeeded - pending)
