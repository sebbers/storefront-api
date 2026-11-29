"""Ledger subscribers and the daily reconciliation job.

The subscribers run inside the emitter's transaction (app.events): if posting fails, the
payment or refund rolls back with it and is retried, so money never moves without a ledger
transaction. Posting is idempotent, so a redelivered event posts nothing new.
"""

from typing import Any

from sqlalchemy.orm import Session

from app.clock import Clock
from app.events import on
from app.jobs.registry import periodic
from app.services import ledger, reconciliation

DAY_SECONDS = 86_400


@on("payment.succeeded")
def post_payment(session: Session, *, payment_id: int, **_: Any) -> None:
    ledger.post_payment(session, payment_id)


@on("refund.succeeded")
def post_refund(session: Session, *, refund_id: int, amount_cents: int | None = None, **_: Any) -> None:
    ledger.post_refund(session, refund_id, reported_amount_cents=amount_cents)


@periodic("ledger_reconciliation", every_seconds=DAY_SECONDS)
def reconcile_yesterday(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    """Once per UTC day (the worker dedupes on the day bucket; the run upserts on its date)."""
    now = clock.now()
    reconciliation.reconcile(session, reconciliation.scheduled_day(payload.get("bucket"), now=now), now=now)
