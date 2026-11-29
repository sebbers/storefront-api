"""Payment jobs: process_webhook (provider events) and license_key_shortage (admin alert)."""

from typing import Any

import structlog
from sqlalchemy.orm import Session

from app.clock import Clock
from app.jobs.registry import handler
from app.payments import get_provider
from app.repositories import payments as payments_repo
from app.services import fulfilment, webhooks

log = structlog.get_logger()


@handler("process_webhook")
def process_webhook(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    """One stored webhook event, in this job's single transaction. On failure the error is
    recorded on the webhook_events row (its own small transaction) and the job retries."""
    event_id = int(payload["webhook_event_id"])
    try:
        webhooks.process(session, event_id, payment_provider=get_provider().name, now=clock.now())
    except Exception as exc:
        session.rollback()
        payments_repo.mark_event_failed(session, event_id, repr(exc))
        session.commit()
        raise


@handler("license_key_shortage")
def license_key_shortage(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    fulfilment.alert_shortage(session, payload)
