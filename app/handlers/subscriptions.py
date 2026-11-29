"""Subscriptions: the order.paid subscriber, the renewal scheduler and the renewal job."""

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.clock import Clock
from app.events import on
from app.jobs.registry import handler, periodic
from app.payments import get_provider
from app.services import payment_methods, renewals, subscriptions


@on("order.paid")
def start_or_renew_on_order_paid(session: Session, *, order_id: int, **_: Any) -> None:
    """Checkout / redemption orders start subscriptions; a renewal order paid outside the
    renewal job (3DS completed later, by webhook) advances its period. DB work only."""
    subscriptions.on_order_paid(session, order_id)


@on("payment.succeeded")
def flag_second_payment_for_renewal(session: Session, *, payment_id: int, order_id: int, **_: Any) -> None:
    """A renewal order that is already paid getting another successful payment: flag it."""
    subscriptions.flag_second_payment(session, payment_id=payment_id, order_id=order_id)


@periodic("renewal_scheduler", every_seconds=300)
def renewal_scheduler(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    subscriptions.schedule(session, now=clock.now())


@handler(subscriptions.RENEW_JOB)
def renew_subscription(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    failed_payment_id = payload.get("failed_payment_id")
    if failed_payment_id is not None:
        renewals.settle_failed_charge(session, int(payload["subscription_id"]), int(failed_payment_id), now=clock.now())
        return
    period_end = payload.get("period_end")
    retry_count = payload.get("retry_count")
    renewals.renew_subscription(
        session,
        get_provider(),
        int(payload["subscription_id"]),
        now=clock.now(),
        period_end=datetime.fromisoformat(period_end) if period_end else None,
        retry_count=int(retry_count) if retry_count is not None else None,
    )


@handler(payment_methods.DETACH_JOB)
def detach_payment_method(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    payment_methods.detach_at_provider(session, get_provider(), int(payload["payment_method_id"]))
