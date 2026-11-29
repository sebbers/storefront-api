"""Usage billing jobs and subscribers.

- invoice_scheduler (hourly): enqueue the invoice run for the previous month. Its dedupe key
  "invoice-run:YYYY-MM" means the run is enqueued once per month however many times (and on
  however many workers) the scheduler fires.
- invoice_run: run app.services.invoicing.run for the period. The run is idempotent, so a
  retried job (a crash, an expired lease) bills nothing twice. Provider errors leave those
  invoices for a retry, and a customer whose invoice failed to build doesn't stop the others:
  the job raises at the end so the queue reruns it with backoff.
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


@on("order.paid")
def mark_invoice_paid(session: Session, order_id: int, **_: Any) -> None:
    invoicing.on_order_paid(session, order_id)
