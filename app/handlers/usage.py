"""Usage billing jobs and subscribers.

- invoice_scheduler (hourly): enqueue the invoice run for the previous month. Its dedupe key
  "invoice-run:YYYY-MM" means the run is enqueued once per month however many times (and on
  however many workers) the scheduler fires.
- invoice_run: run app.services.invoicing.run for the period. The run is idempotent, so a
  retried job (a crash, an expired lease) bills nothing twice. Provider errors leave those
  invoices for a retry, and a customer whose invoice failed to build doesn't stop the others:
  the job raises at the end so the queue reruns it with backoff.
- invoice_retry_scheduler (every 5 minutes): enqueue the due automatic retries of open
  invoices (+1, +3, +5 days after the first failure), once each (deduped per retry).
- invoice_retry: one automatic retry. A provider error raises so the queue reruns it; the
  rerun replays the same unrecorded attempt rather than charging anew. So does finding the
  invoice busy (a pay request holds its charge lock): skipping would lose the retry, since
  its job is deduped. A retry whose job went dead is enqueued again by the scheduler (a
  ":rerun:<n>" key), so the schedule recovers once the provider does.
- order.paid: mark the order's usage invoice paid, whichever path paid the order.
"""

from typing import Any

from sqlalchemy.orm import Session

from app.clock import Clock
from app.domain.tiers import parse_period
from app.events import on
from app.jobs.registry import handler, periodic
from app.payments import get_provider
from app.services import invoicing


@periodic("invoice_scheduler", every_seconds=3600)
def schedule_invoice_run(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    invoicing.schedule_previous_month(session, now=clock.now())


@handler("invoice_run")
def invoice_run(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    summary = invoicing.run(session, get_provider(), period=parse_period(str(payload["period"])), now=clock.now())
    if summary.errors:
        raise RuntimeError(f"invoice run {summary.period}: {summary.errors} invoice(s) or charge(s) failed; retrying")


@periodic("invoice_retry_scheduler", every_seconds=300)
def schedule_invoice_retries(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    invoicing.schedule_retries(session, now=clock.now())


@handler(invoicing.INVOICE_RETRY_JOB)
def invoice_retry(session: Session, payload: dict[str, Any], clock: Clock) -> None:
    outcome = invoicing.charge_invoice(
        session,
        get_provider(),
        int(payload["invoice_id"]),
        now=clock.now(),
        mode="retry",
        retry_count=int(payload["retry_count"]),
    )
    if outcome == "error":
        raise RuntimeError(f"invoice {payload['invoice_id']}: provider error on retry; retrying")
    if outcome == "busy":
        raise RuntimeError(f"invoice {payload['invoice_id']}: being charged by another runner; retrying")


@on("order.paid")
def mark_invoice_paid(session: Session, order_id: int, **_: Any) -> None:
    invoicing.on_order_paid(session, order_id)
