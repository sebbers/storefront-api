"""Subscriptions: starting them from paid orders, applying paid renewals, the scheduler, and
the customer and admin actions (cancel, resume, change card, retry now).

Every status change goes through app.domain.subscription_state, writes a subscription_events
row in the same transaction, emits "subscription.changed" and is logged. System changes that
move money (renewed, past due, canceled) are also audited; admin actions are audited with the
admin as actor.

The renewal job itself (lock, price, charge, record) is app.services.renewals.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.domain import subscription_state
from app.domain.billing_periods import add_interval, period_discount_cents, trial_end
from app.domain.subscription_state import SubscriptionEvent, SubscriptionStatus
from app.emails import enqueue_email
from app.errors import AppError, Conflict, NotFound
from app.events import emit
from app.jobs.queue import enqueue
from app.repositories import payment_methods as pm_repo
from app.repositories import payments as payments_repo
from app.repositories import subscriptions as repo
from app.repositories.payment_methods import PaymentMethod
from app.repositories.payments import PendingAction
from app.repositories.subscriptions import Subscription, SubscriptionView

log = structlog.get_logger()

RENEW_JOB = "renew_subscription"
TRIAL_ENDING_NOTICE = timedelta(days=3)
SCHEDULER_BATCH = 500


# --- transitions --------------------------------------------------------------------------


def transition(
    session: Session,
    sub: Subscription,
    event: SubscriptionEvent,
    *,
    reason: str,
    order_id: int | None,
    now: datetime,
) -> SubscriptionStatus:
    """Validate `event` against the state machine and record it (event row, domain event, log).
    The caller writes the subscription row itself, in the same transaction."""
    current: SubscriptionStatus = sub.status  # type: ignore[assignment]
    new = subscription_state.next_status(current, event)
    repo.insert_event(session, sub.id, from_status=current, to_status=new, reason=reason, order_id=order_id, now=now)
    if new != current:
        emit(session, "subscription.changed", subscription_id=sub.id, from_status=current, to_status=new)
    log.info("subscription.status", subscription_id=sub.id, from_status=current, to_status=new, reason=reason)
    return new


def note(session: Session, sub: Subscription, *, reason: str, now: datetime, order_id: int | None = None) -> None:
    """A history entry that doesn't change the status (cancel requested, resumed)."""
    repo.insert_event(
        session, sub.id, from_status=sub.status, to_status=sub.status, reason=reason, order_id=order_id, now=now
    )


def _url() -> str:
    return f"{get_settings().app_url}/account/subscriptions"


def send_canceled_email(session: Session, sub: Subscription, *, reason: str, ended_at: datetime) -> None:
    email, name = repo.user_contact(session, sub.user_id)
    terms = repo.price_terms(session, sub.price_id)
    enqueue_email(
        session,
        to=email,
        template="subscription_canceled",
        context={
            "name": name,
            "product_name": terms.product_name if terms else "",
            "reason": reason,
            "ended_at": ended_at.isoformat(),
            "url": _url(),
        },
        dedupe_key=f"subscription_canceled:{sub.id}",
    )


def end_now(
    session: Session,
    sub: Subscription,
    event: SubscriptionEvent,
    *,
    reason: str,
    now: datetime,
    ended_at: datetime | None = None,
    order_id: int | None = None,
    actor_id: int | None = None,
    email: bool = True,
) -> None:
    """Move a subscription to canceled (ended_at set), email the customer (unless the caller
    sends its own email), audit."""
    ended = ended_at or now
    transition(session, sub, event, reason=reason, order_id=order_id, now=now)
    repo.end(session, sub.id, ended_at=ended, canceled_at=sub.canceled_at or now, now=now)
    audit.record(
        session,
        action="subscription.canceled",
        entity_type="subscription",
        entity_id=sub.id,
        actor_id=actor_id,
        before={"status": sub.status, "current_period_end": sub.current_period_end},
        after={"status": "canceled", "reason": reason, "ended_at": ended},
    )
    if email:
        send_canceled_email(session, sub, reason=reason, ended_at=ended)


COMP_ENDED = "comp_ended"


def comp_card(session: Session, sub: Subscription) -> PaymentMethod | None:
    """The card a comp may renew on: one the customer chose for this subscription
    (change_payment_method), else the newest card they saved after it started (the default
    first). A card saved before the comp began is not consent to pay for it: the comp started
    with no card asked for, and that card came from an unrelated earlier purchase
    (docs/decisions/0008-comp-subscriptions.md)."""
    if sub.payment_method_id is not None and repo.payment_method_chosen(session, sub.id, sub.payment_method_id):
        chosen = pm_repo.get_for_user(session, sub.payment_method_id, sub.user_id)
        if chosen is not None:
            return chosen
    for card in pm_repo.list_for_user(session, sub.user_id):  # default first, then newest
        if card.created_at > sub.created_at:
            return card
    return None


def end_comp(session: Session, sub: Subscription, *, order_id: int | None, now: datetime) -> None:
    """A comp subscription reached its period end with no card: it ends at that period end,
    with no dunning and no "payment failed" email; the customer is invited to subscribe
    (docs/decisions/0008-comp-subscriptions.md). In the caller's transaction."""
    end_now(
        session,
        sub,
        "period_ended_canceled",
        reason=COMP_ENDED,
        now=now,
        ended_at=sub.current_period_end,
        order_id=order_id,
        email=False,
    )
    email, name = repo.user_contact(session, sub.user_id)
    terms = repo.price_terms(session, sub.price_id)
    enqueue_email(
        session,
        to=email,
        template="comp_ended",
        context={
            "name": name,
            "product_name": terms.product_name if terms else "",
            "ended_at": sub.current_period_end.isoformat(),
            "amount_cents": terms.amount_cents * sub.quantity if terms else 0,
            "currency": terms.currency if terms else "USD",
            "interval": terms.interval if terms else "month",
            "url": f"{get_settings().app_url}/products",
        },
        dedupe_key=f"comp_ended:{sub.id}",
    )
    log.info("subscription.comp_ended", subscription_id=sub.id)


# --- starting subscriptions from paid orders ----------------------------------------------


def on_order_paid(session: Session, order_id: int) -> None:
    """The order.paid subscriber: start subscriptions for a checkout or redemption order, or
    apply a renewal order that was paid outside the renewal job (3DS completed later)."""
    order = repo.order_ref(session, order_id)
    if order is None:
        return
    if order.kind in ("checkout", "redemption"):
        start_from_order(session, order_id)
    elif order.kind == "renewal":
        apply_renewal_paid(session, order_id)


def start_from_order(session: Session, order_id: int) -> list[int]:
    """One subscription per recurring (product, price) of a paid order. Idempotent: an order
    that already started a subscription for a product starts nothing again, and a user who
    already has a live subscription to the product keeps it untouched (the partial unique
    index decides; the skip is logged and audited). Returns the new subscription ids."""
    order = repo.order_ref(session, order_id)
    if order is None or order.kind not in ("checkout", "redemption") or order.paid_at is None:
        return []
    items = repo.recurring_items(session, order_id)
    if not items:
        return []
    paid_at = order.paid_at
    default_pm = pm_repo.default_for_user(session, order.user_id)
    discount = repo.discount_terms(session, order.discount_id) if order.discount_id is not None else None
    created: list[int] = []
    for item in items:
        if repo.started_from_order(session, order_id=order_id, product_id=item.product_id) is not None:
            continue
        terms = repo.price_terms(session, item.price_id)
        if terms is None or terms.interval is None:
            log.error("subscription.start_bad_price", order_id=order_id, price_id=item.price_id)
            continue
        status = subscription_state.initial_status(trial_days=terms.trial_days)
        if status == "trialing":
            end = trial_end(paid_at, terms.trial_days)
            anchor = end.day  # billing starts when the trial ends
        else:
            anchor = paid_at.day
            end = add_interval(paid_at, terms.interval, terms.interval_count, anchor)  # type: ignore[arg-type]
        discount_id: int | None = None
        remaining: int | None = None
        if discount is not None and item.discount_cents > 0 and discount.duration in ("repeating", "forever"):
            discount_id = discount.id
            # The first period was discounted on this order.
            remaining = (discount.duration_periods or 1) - 1 if discount.duration == "repeating" else None
        sub_id = repo.insert_live(
            session,
            user_id=order.user_id,
            product_id=item.product_id,
            price_id=item.price_id,
            quantity=item.quantity,
            status=status,
            period_start=paid_at,
            period_end=end,
            anchor_day=anchor,
            payment_method_id=default_pm.id if default_pm is not None else None,
            discount_id=discount_id,
            discount_periods_remaining=remaining,
            now=paid_at,
        )
        if sub_id is None:
            existing = repo.live_for_product(session, order.user_id, item.product_id)
            log.warning(
                "subscription.start_skipped_live_exists",
                order_id=order_id,
                product_id=item.product_id,
                existing_subscription_id=existing.id if existing else None,
            )
            audit.record(
                session,
                action="subscription.start_skipped",
                entity_type="order",
                entity_id=order_id,
                after={
                    "reason": "live_subscription_exists",
                    "product_id": item.product_id,
                    "existing_subscription_id": existing.id if existing else None,
                },
            )
            continue
        repo.insert_event(
            session, sub_id, from_status=None, to_status=status, reason="started", order_id=order_id, now=paid_at
        )
        emit(session, "subscription.changed", subscription_id=sub_id, from_status=None, to_status=status)
        audit.record(
            session,
            action="subscription.created",
            entity_type="subscription",
            entity_id=sub_id,
            after={
                "order_id": order_id,
                "product_id": item.product_id,
                "price_id": item.price_id,
                "quantity": item.quantity,
                "status": status,
                "current_period_end": end,
            },
        )
        log.info("subscription.started", subscription_id=sub_id, order_id=order_id, status=status)
        created.append(sub_id)
    return created


def apply_renewal_paid(session: Session, order_id: int) -> bool:
    """Extend the period a paid renewal order pays for. Idempotent per order (a 'renewed'
    subscription_events row with this order id), and only when the subscription is still on
    the period the order was created for. Returns True if it advanced the period."""
    order = repo.order_ref(session, order_id)
    if order is None or order.kind != "renewal" or order.subscription_id is None or order.period_start is None:
        return False
    if order.paid_at is None:
        return False
    sub = repo.lock(session, order.subscription_id)
    if sub is None or repo.has_event(session, sub.id, order_id=order.id, reason="renewed"):
        return False
    if sub.status == "canceled":
        audit.record(
            session,
            action="subscription.renewal_paid_after_cancel",
            entity_type="subscription",
            entity_id=sub.id,
            after={"order_id": order.id, "total_cents": order.total_cents},
        )
        log.error("subscription.renewal_paid_after_cancel", subscription_id=sub.id, order_id=order.id)
        return False
    if sub.current_period_end != order.period_start:
        log.warning(
            "subscription.renewal_period_mismatch",
            subscription_id=sub.id,
            order_id=order.id,
            period_start=order.period_start,
            current_period_end=sub.current_period_end,
        )
        return False
    terms = repo.price_terms(session, sub.price_id)
    assert terms is not None and terms.interval is not None
    new_end = add_interval(order.period_start, terms.interval, terms.interval_count, sub.anchor_day)  # type: ignore[arg-type]
    remaining = sub.discount_periods_remaining
    if order.discount_cents > 0 and remaining is not None and remaining > 0:
        remaining -= 1
    now = order.paid_at
    new_status = transition(session, sub, "payment_succeeded", reason="renewed", order_id=order.id, now=now)
    repo.advance_period(
        session,
        sub.id,
        status=new_status,
        period_start=order.period_start,
        period_end=new_end,
        discount_periods_remaining=remaining,
        now=now,
    )
    audit.record(
        session,
        action="subscription.renewed",
        entity_type="subscription",
        entity_id=sub.id,
        before={"status": sub.status, "current_period_end": sub.current_period_end, "retry_count": sub.retry_count},
        after={"status": new_status, "current_period_end": new_end, "order_id": order.id},
    )
    _renewal_receipt(session, sub, order, terms.product_name, period_end=new_end)
    return True


def _renewal_receipt(
    session: Session, sub: Subscription, order: repo.OrderRef, product_name: str, *, period_end: datetime
) -> None:
    """The renewal receipt. It shares fulfilment's receipt dedupe key ("receipt:<order id>"),
    so the customer gets exactly one receipt per renewal order whichever is enqueued first:
    this runs inside mark_order_paid's "order.paid" emit, before its generic receipt."""
    email, name = repo.user_contact(session, sub.user_id)
    enqueue_email(
        session,
        to=email,
        template="renewal_receipt",
        context={
            "name": name,
            "product_name": product_name,
            "order_number": order.number,
            "amount_cents": order.total_cents,
            "currency": order.currency,
            "period_start": (order.period_start or sub.current_period_end).isoformat(),
            "period_end": period_end.isoformat(),
            "url": _url(),
        },
        dedupe_key=f"receipt:{order.id}",
    )


def flag_second_payment(session: Session, *, payment_id: int, order_id: int) -> bool:
    """The payment.succeeded subscriber, for renewal orders: a payment that succeeds for an
    order that is already paid is a second charge for the same period (an old intent the
    customer authenticated or the bank settled after a retry paid, or a crashed attempt on a
    card the customer since replaced). mark_order_paid ignores it, so audit it for a person
    to refund. The caller holds the order lock. Returns True if it flagged."""
    order = repo.order_ref(session, order_id)
    if order is None or order.kind != "renewal" or order.status not in ("paid", "partially_refunded", "refunded"):
        return False
    if not repo.other_succeeded_payment(session, order_id=order_id, payment_id=payment_id):
        return False  # this same payment is what paid the order
    audit.record(
        session,
        action="payment.needs_review",
        entity_type="payment",
        entity_id=payment_id,
        after={
            "reason": "second_payment_for_paid_order",
            "order_id": order_id,
            "subscription_id": order.subscription_id,
        },
    )
    log.error("renewal.second_payment", payment_id=payment_id, order_id=order_id)
    return True


# --- scheduler ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Scheduled:
    renewals: int
    retries: int
    trial_notices: int
    settlements: int = 0


def retry_dedupe_key(subscription_id: int, period_end: datetime, retry_count: int) -> str:
    """Once per retry of one dunning episode. The period is in the key because retry_count
    starts again at 0 after a recovery, and the jobs dedupe index is permanent: without it the
    next period's dunning would reuse (and be blocked by) the last period's keys."""
    return f"retry:{subscription_id}:{period_end.isoformat()}:{retry_count}"


def schedule(session: Session, *, now: datetime) -> Scheduled:
    """The renewal_scheduler periodic job. Every enqueue is deduped, so running it twice (or
    on two workers) enqueues each renewal, retry and notice once."""
    renewals = retries = notices = settlements = 0
    for due in repo.due_for_renewal(session, now=now, limit=SCHEDULER_BATCH):
        end_iso = due.current_period_end.isoformat()
        if enqueue(
            session,
            RENEW_JOB,
            {"subscription_id": due.id, "period_end": end_iso},
            dedupe_key=f"renew:{due.id}:{end_iso}",
            run_at=now,
        ):
            renewals += 1
    for due in repo.due_for_retry(session, now=now, limit=SCHEDULER_BATCH):
        if enqueue(
            session,
            RENEW_JOB,
            {"subscription_id": due.id, "retry_count": due.retry_count},
            dedupe_key=retry_dedupe_key(due.id, due.current_period_end, due.retry_count),
            run_at=now,
        ):
            retries += 1
    for failed in repo.failed_processing_charges(session, now=now, limit=SCHEDULER_BATCH):
        # A charge that came back `processing` and later failed by webhook: start dunning.
        if enqueue(
            session,
            RENEW_JOB,
            {"subscription_id": failed.subscription_id, "failed_payment_id": failed.payment_id},
            dedupe_key=f"settle:{failed.subscription_id}:{failed.payment_id}",
            run_at=now,
        ):
            settlements += 1
    for due in repo.trials_ending(session, now=now, until=now + TRIAL_ENDING_NOTICE, limit=SCHEDULER_BATCH):
        if _trial_ending_email(session, due.id, due.current_period_end):
            notices += 1
    if renewals or retries or notices or settlements:
        log.info(
            "renewal_scheduler.enqueued",
            renewals=renewals,
            retries=retries,
            trial_notices=notices,
            settlements=settlements,
        )
    return Scheduled(renewals, retries, notices, settlements)


def _trial_ending_email(session: Session, subscription_id: int, trial_ends_at: datetime) -> bool:
    v = repo.view(session, subscription_id)
    if v is None:
        return False
    _, amount = next_charge(v)
    if amount and repo.is_comp(session, subscription_id):
        sub = repo.get(session, subscription_id)
        if sub is not None and comp_card(session, sub) is None:
            # This comp ends quietly at the trial end (comp_ended email), nothing is charged:
            # "your card will be charged" would be wrong.
            return False
    return (
        enqueue_email(
            session,
            to=v.user_email,
            template="trial_ending",
            context={
                "product_name": v.product_name,
                "trial_ends_at": trial_ends_at.isoformat(),
                "amount_cents": amount or 0,
                "currency": v.currency,
                "url": _url(),
            },
            dedupe_key=f"trial_ending:{subscription_id}:{trial_ends_at.isoformat()}",
        )
        is not None
    )


# --- reads --------------------------------------------------------------------------------


def next_charge(v: SubscriptionView) -> tuple[datetime | None, int | None]:
    """When and how much the next charge will be (before tax), or (None, None) if none is
    coming: the subscription ended or is set to cancel at the period end."""
    sub = v.sub
    if not subscription_state.is_live(sub.status) or sub.cancel_at_period_end:
        return None, None
    at = sub.next_retry_at if sub.status == "past_due" and sub.next_retry_at else sub.current_period_end
    subtotal = v.unit_amount_cents * sub.quantity
    discount = 0
    if v.discount_kind is not None and (sub.discount_periods_remaining is None or sub.discount_periods_remaining > 0):
        discount = period_discount_cents(
            subtotal,
            kind=v.discount_kind,
            percent_off=v.discount_percent_off,
            amount_off_cents=v.discount_amount_off_cents,
        )
    return at, subtotal - discount


def list_for_user(session: Session, user_id: int) -> list[SubscriptionView]:
    return repo.list_for_user(session, user_id)


def payment_actions(session: Session, subscription_ids: list[int]) -> dict[int, PendingAction]:
    """subscription id -> its current period's renewal charge waiting for 3D Secure, if any."""
    orders = repo.current_renewal_orders(session, subscription_ids)
    actions = payments_repo.pending_actions(session, list(orders.values()))
    return {sid: actions[oid] for sid, oid in orders.items() if oid in actions}


def _owned(session: Session, user_id: int, subscription_id: int) -> Subscription:
    sub = repo.lock(session, subscription_id)
    if sub is None or sub.user_id != user_id:
        raise NotFound("subscription")
    return sub


def _view(session: Session, subscription_id: int) -> SubscriptionView:
    v = repo.view(session, subscription_id)
    if v is None:
        raise NotFound("subscription")
    return v


# --- customer actions ---------------------------------------------------------------------


def cancel_at_period_end(session: Session, sub: Subscription, *, now: datetime, actor_id: int | None, by: str) -> None:
    if not subscription_state.is_live(sub.status):
        raise Conflict("subscription_not_active", "This subscription has already ended")
    if sub.cancel_at_period_end:
        return
    repo.set_cancel_at_period_end(session, sub.id, cancel=True, canceled_at=now, now=now)
    note(session, sub, reason=f"cancel_requested:{by}", now=now)
    audit.record(
        session,
        action="subscription.cancel_at_period_end",
        entity_type="subscription",
        entity_id=sub.id,
        actor_id=actor_id,
        before={"cancel_at_period_end": False},
        after={"cancel_at_period_end": True, "current_period_end": sub.current_period_end, "by": by},
    )


def cancel(session: Session, user_id: int, subscription_id: int, *, now: datetime) -> SubscriptionView:
    """Cancel at the end of the current period. Idempotent."""
    sub = _owned(session, user_id, subscription_id)
    cancel_at_period_end(session, sub, now=now, actor_id=user_id, by="customer")
    session.commit()
    return _view(session, subscription_id)


def resume(session: Session, user_id: int, subscription_id: int, *, now: datetime) -> SubscriptionView:
    """Undo a pending cancel while the subscription is still live and its period hasn't ended
    (once it has, the renewal job is about to end it). Idempotent."""
    sub = _owned(session, user_id, subscription_id)
    if not subscription_state.is_live(sub.status):
        raise Conflict("subscription_ended", "This subscription has ended: subscribe again instead")
    if sub.cancel_at_period_end:
        if sub.status != "past_due" and sub.current_period_end <= now:
            raise Conflict("subscription_period_ended", "This subscription's period has already ended")
        repo.set_cancel_at_period_end(session, sub.id, cancel=False, canceled_at=None, now=now)
        note(session, sub, reason="resumed", now=now)
        audit.record(
            session,
            action="subscription.resumed",
            entity_type="subscription",
            entity_id=sub.id,
            actor_id=user_id,
            before={"cancel_at_period_end": True},
            after={"cancel_at_period_end": False},
        )
        session.commit()
    return _view(session, subscription_id)


def enqueue_retry(session: Session, sub: Subscription, *, dedupe_key: str, now: datetime) -> int | None:
    return enqueue(
        session,
        RENEW_JOB,
        {"subscription_id": sub.id, "retry_count": sub.retry_count},
        dedupe_key=dedupe_key,
        run_at=now,
    )


def change_payment_method(
    session: Session, user_id: int, subscription_id: int, payment_method_id: int, *, now: datetime
) -> SubscriptionView:
    """Switch the card a subscription is charged to. A past-due subscription is retried right
    away with the new card (SPEC "Renewals")."""
    sub = _owned(session, user_id, subscription_id)
    if not subscription_state.is_live(sub.status):
        raise Conflict("subscription_not_active", "This subscription has already ended")
    pm = pm_repo.get_for_user(session, payment_method_id, user_id)
    if pm is None:
        raise NotFound("payment_method")
    if sub.payment_method_id != pm.id:
        repo.set_payment_method(session, sub.id, pm.id, now=now)
        audit.record(
            session,
            action="subscription.payment_method_changed",
            entity_type="subscription",
            entity_id=sub.id,
            actor_id=user_id,
            before={"payment_method_id": sub.payment_method_id},
            after={"payment_method_id": pm.id},
        )
    if sub.status == "past_due":
        enqueue_retry(
            session,
            sub,
            dedupe_key=f"card_retry:{sub.id}:{sub.current_period_end.isoformat()}:{sub.retry_count}:{pm.id}",
            now=now,
        )
        log.info("subscription.retry_after_card_change", subscription_id=sub.id, retry_count=sub.retry_count)
    session.commit()
    return _view(session, subscription_id)


# --- admin --------------------------------------------------------------------------------


def admin_list(session: Session, *, status: str | None, after_id: int | None, limit: int) -> list[SubscriptionView]:
    return repo.list_admin(session, status=status, after_id=after_id, limit=limit)


@dataclass(frozen=True)
class AdminDetail:
    view: SubscriptionView
    events: list[repo.Event]
    orders: list[repo.OrderRef]


def admin_detail(session: Session, subscription_id: int) -> AdminDetail:
    v = _view(session, subscription_id)
    return AdminDetail(v, repo.events(session, subscription_id), repo.renewal_orders(session, subscription_id))


def admin_cancel(
    session: Session, actor_id: int | None, subscription_id: int, *, at_period_end: bool, now: datetime
) -> AdminDetail:
    sub = repo.lock(session, subscription_id)
    if sub is None:
        raise NotFound("subscription")
    if not subscription_state.is_live(sub.status) and sub.status != "incomplete":
        raise Conflict("subscription_ended", "This subscription has already ended")
    if at_period_end:
        if sub.status == "incomplete":
            raise Conflict("subscription_not_active", "An incomplete subscription can only be canceled now")
        cancel_at_period_end(session, sub, now=now, actor_id=actor_id, by="admin")
    else:
        end_now(session, sub, "cancel_now", reason="admin_canceled", now=now, actor_id=actor_id)
    session.commit()
    return admin_detail(session, subscription_id)


def admin_retry(session: Session, actor_id: int | None, subscription_id: int, *, now: datetime) -> AdminDetail:
    """Queue an immediate payment retry for a past-due subscription."""
    sub = repo.lock(session, subscription_id)
    if sub is None:
        raise NotFound("subscription")
    if sub.status != "past_due":
        raise Conflict("subscription_not_past_due", "Only a past-due subscription can be retried")
    job_id = enqueue_retry(
        session, sub, dedupe_key=f"admin_retry:{sub.id}:{sub.retry_count}:{int(now.timestamp())}", now=now
    )
    audit.record(
        session,
        action="subscription.retry_requested",
        entity_type="subscription",
        entity_id=sub.id,
        actor_id=actor_id,
        after={"retry_count": sub.retry_count, "job_id": job_id},
    )
    session.commit()
    return admin_detail(session, subscription_id)


def parse_after(values: list[Any] | None) -> int | None:
    if values is None:
        return None
    try:
        (after_id,) = values
        return int(after_id)
    except (ValueError, TypeError) as exc:
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after") from exc
