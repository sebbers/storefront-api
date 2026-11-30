"""Account subscriptions: list, cancel at period end, resume, switch card."""

from typing import Any

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.repositories.payments import PendingAction
from app.repositories.subscriptions import SubscriptionView
from app.schemas.common import ErrorResponse
from app.schemas.subscriptions import (
    PaymentActionOut,
    PaymentMethodSummary,
    SubscriptionOut,
    SubscriptionPaymentMethodIn,
)
from app.services import subscriptions as service

router = APIRouter(prefix="/account/subscriptions", tags=["account"])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {**ERRORS, 409: {"model": ErrorResponse}}


def payment_action(action: PendingAction | None) -> PaymentActionOut | None:
    if action is None:
        return None
    return PaymentActionOut(
        client_secret=action.client_secret,
        order_number=action.order_number,
        amount_cents=action.amount_cents,
        currency=action.currency,
    )


def subscription_fields(v: SubscriptionView, action: PendingAction | None = None) -> dict[str, Any]:
    """The SubscriptionOut fields for a view (shared with the admin routes)."""
    s = v.sub
    next_at, next_amount = service.next_charge(v)
    return {
        "id": s.id,
        "product_id": s.product_id,
        "product_name": v.product_name,
        "price_id": s.price_id,
        "status": s.status,
        "quantity": s.quantity,
        "unit_amount_cents": v.unit_amount_cents,
        "currency": v.currency,
        "interval": v.interval,
        "interval_count": v.interval_count,
        "current_period_start": s.current_period_start,
        "current_period_end": s.current_period_end,
        "trial_ends_at": s.current_period_end if s.status == "trialing" else None,
        "cancel_at_period_end": s.cancel_at_period_end,
        "canceled_at": s.canceled_at,
        "ended_at": s.ended_at,
        "payment_method_id": s.payment_method_id,
        "payment_method": (
            PaymentMethodSummary(brand=v.payment_method_brand, last4=v.payment_method_last4)
            if v.payment_method_brand is not None
            else None
        ),
        "has_discount": v.discount_kind is not None,
        "discount_periods_remaining": s.discount_periods_remaining if v.discount_kind is not None else None,
        "next_charge_at": next_at,
        "next_charge_amount_cents": next_amount,
        "created_at": s.created_at,
        "payment_action": payment_action(action),
    }


def _outs(db: Session, views: list[SubscriptionView]) -> list[SubscriptionOut]:
    actions = service.payment_actions(db, [v.sub.id for v in views])
    return [SubscriptionOut(**subscription_fields(v, actions.get(v.sub.id))) for v in views]


def _out(db: Session, v: SubscriptionView) -> SubscriptionOut:
    return _outs(db, [v])[0]


@router.get("", operation_id="listAccountSubscriptions", response_model=list[SubscriptionOut], responses=ERRORS)
def list_subscriptions(db: DB, user: User) -> list[SubscriptionOut]:
    """Live subscriptions first, then ended ones, each with its next charge date and amount.
    `payment_action` is set when the current renewal charge needs 3D Secure: pass its
    `client_secret` to stripe.confirmCardPayment; the webhook then completes the payment."""
    return _outs(db, service.list_for_user(db, user.id))


@router.post(
    "/{subscription_id}/cancel",
    operation_id="cancelAccountSubscription",
    response_model=SubscriptionOut,
    responses=CONFLICT,
)
def cancel_subscription(subscription_id: int, db: DB, user: User, clock: ClockDep) -> SubscriptionOut:
    """Cancel at the end of the current period (no refund, no further charges). Idempotent.
    409 `subscription_not_active` if it already ended."""
    return _out(db, service.cancel(db, user.id, subscription_id, now=clock.now()))


@router.post(
    "/{subscription_id}/resume",
    operation_id="resumeAccountSubscription",
    response_model=SubscriptionOut,
    responses=CONFLICT,
)
def resume_subscription(subscription_id: int, db: DB, user: User, clock: ClockDep) -> SubscriptionOut:
    """Undo a pending cancel. 409 `subscription_ended` once it has ended, or
    `subscription_period_ended` if the period is over and it is about to end."""
    return _out(db, service.resume(db, user.id, subscription_id, now=clock.now()))


@router.put(
    "/{subscription_id}/payment-method",
    operation_id="updateSubscriptionPaymentMethod",
    response_model=SubscriptionOut,
    responses=CONFLICT,
)
def update_payment_method(
    subscription_id: int, body: SubscriptionPaymentMethodIn, db: DB, user: User, clock: ClockDep
) -> SubscriptionOut:
    """Charge this subscription to another saved card (404 `payment_method_not_found` unless
    it is yours). A past-due subscription is retried right away with the new card."""
    return _out(
        db, service.change_payment_method(db, user.id, subscription_id, body.payment_method_id, now=clock.now())
    )
