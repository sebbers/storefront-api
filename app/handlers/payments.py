"""Payment jobs: process_webhook (provider events), license_key_shortage (admin alert), and two
periodic sweeps: refunds_retry_pending (refunds a transient provider error left pending) and
checkout_expire_setups (free-trial orders whose card was never collected)."""

from typing import Any

import structlog
from sqlalchemy.orm import Session

from app.clock import Clock
from app.jobs.registry import handler, periodic
from app.payments import get_provider
from app.repositories import payments as payments_repo
from app.services import checkout, fulfilment, refunds, webhooks

log = structlog.get_logger()


@handler("process_webhook")
def process_webhook(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    """One stored webhook event, in this job's single transaction. On failure the error is
    recorded on the webhook_events row (its own small transaction) and the job retries."""
    event_id = int(payload["webhook_event_id"])
    provider = get_provider()
    try:
        # Provider calls first, with no row locked; then the one locking transaction.
        card = webhooks.card_to_save(session, provider, event_id, payment_provider=provider.name)
        webhooks.process(session, event_id, payment_provider=provider.name, now=clock.now(), card=card)
    except Exception as exc:
        session.rollback()
        payments_repo.mark_event_failed(session, event_id, repr(exc))
        session.commit()
        raise


@handler("license_key_shortage")
def license_key_shortage(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    fulfilment.alert_shortage(session, payload)


@periodic("refunds_retry_pending", every_seconds=300)
def refunds_retry_pending(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    result = refunds.retry_stale_pending(session, get_provider(), now=clock.now())
    if result.retried or result.flagged or result.still_pending:
        log.info("refunds.retry_pending", retried=result.retried, pending=result.still_pending, flagged=result.flagged)


@periodic("checkout_expire_setups", every_seconds=900)
def checkout_expire_setups(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    canceled = checkout.expire_abandoned_setups(session, now=clock.now(), provider=get_provider())
    if canceled:
        log.info("checkout.expired_setups", canceled=canceled)
