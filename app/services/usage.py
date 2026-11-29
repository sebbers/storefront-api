"""Usage ingestion and the customer's running usage for the current month.

Ingestion is idempotent on the client's key: UNIQUE (user_id, idempotency_key) on
usage_events. For each event, in order:

1. The key is already stored -> if the request describes the same event (same meter, same
   quantity, and the same occurred_at when one is given) it is a duplicate and the stored
   event comes back (200); otherwise 409 idempotency_key_conflict. The stored event wins even
   if its meter was deactivated since or it is now older than the ingestion window: a retry
   of an accepted event must not turn into an error.
2. Otherwise validate: the meter exists and is active (404 meter_not_found), occurred_at is
   at most 5 minutes in the future (clock skew) and at most 35 days old (a month plus slack,
   so late events still reach an invoice run, see docs/decisions/0005-usage-billing.md).
3. INSERT ... ON CONFLICT (user_id, idempotency_key) DO NOTHING. Two identical requests at
   the same moment: one inserts; the other's INSERT waits on the unique index, does nothing,
   then reads the committed row and answers as a duplicate (or a conflict, if it differs).

A batch (max 500) runs the same steps for every event in one transaction, with one INSERT
for all new events, and reports per event: created / duplicate / rejected (with the error).
A key repeated inside one batch is treated like a retry of its first occurrence.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy.orm import Session

from app.domain.tiers import (
    Aggregation,
    Period,
    TieredAmount,
    TierError,
    UsageTotals,
    billable_quantity,
    parse_tiers,
    period_containing,
    price_tiers,
)
from app.errors import AppError, Conflict, NotFound
from app.repositories import usage as repo
from app.repositories.usage import Meter, NewEvent, UsageEvent

FUTURE_TOLERANCE = timedelta(minutes=5)
MAX_AGE = timedelta(days=35)
CURRENCY = "USD"


@dataclass(frozen=True)
class EventInput:
    meter_key: str
    quantity: int
    occurred_at: datetime | None
    idempotency_key: str


@dataclass(frozen=True)
class IngestResult:
    index: int
    idempotency_key: str
    status: Literal["created", "duplicate", "rejected"]
    event: UsageEvent | None = None
    error: AppError | None = None


def _conflict() -> Conflict:
    return Conflict(
        "idempotency_key_conflict",
        "This idempotency_key was already used for a different usage event",
        field="idempotency_key",
    )


def _same_event(stored: UsageEvent, item: EventInput) -> bool:
    return (
        stored.meter_key == item.meter_key
        and stored.quantity == item.quantity
        and (item.occurred_at is None or stored.occurred_at == item.occurred_at)
    )


def _validate(item: EventInput, meters: dict[str, Meter], now: datetime) -> tuple[Meter, datetime]:
    meter = meters.get(item.meter_key)
    if meter is None or not meter.active:
        raise NotFound("meter")
    occurred_at = item.occurred_at or now
    if occurred_at > now + FUTURE_TOLERANCE:
        raise AppError(
            "occurred_at_in_future", "occurred_at is more than 5 minutes in the future", field="occurred_at", status=422
        )
    if occurred_at < now - MAX_AGE:
        raise AppError("occurred_at_too_old", "occurred_at is more than 35 days ago", field="occurred_at", status=422)
    return meter, occurred_at


def ingest(session: Session, user_id: int, items: list[EventInput], *, now: datetime) -> list[IngestResult]:
    """Record a list of events for the user, idempotently. One transaction; commits."""
    keys = list({i.idempotency_key for i in items})
    stored = repo.events_by_key(session, user_id, keys)
    meters = repo.meters_by_key(session, list({i.meter_key for i in items}))

    decided: dict[int, IngestResult] = {}  # outcomes known before the INSERT
    first_in_batch: dict[str, EventInput] = {}  # key -> the item that will insert it
    new_events: list[NewEvent] = []
    for index, item in enumerate(items):
        key = item.idempotency_key
        if key in stored:
            if _same_event(stored[key], item):
                decided[index] = IngestResult(index, key, "duplicate", event=stored[key])
            else:
                decided[index] = IngestResult(index, key, "rejected", error=_conflict())
            continue
        if key in first_in_batch:
            continue  # a repeat inside the batch: resolved after the insert, against the stored row
        try:
            meter, occurred_at = _validate(item, meters, now)
        except AppError as exc:
            decided[index] = IngestResult(index, key, "rejected", error=exc)
            continue
        first_in_batch[key] = item
        new_events.append(NewEvent(meter.id, item.quantity, occurred_at, key))

    inserted = repo.insert_events(session, user_id, new_events)
    pending_keys = [e.idempotency_key for e in new_events]
    after = repo.events_by_key(session, user_id, pending_keys) if pending_keys else {}
    session.commit()

    results: list[IngestResult] = []
    claimed: set[str] = set()  # keys whose first occurrence in this request reported "created"
    for index, item in enumerate(items):
        if index in decided:
            results.append(decided[index])
            continue
        key = item.idempotency_key
        event = after[key]
        if key in inserted and key not in claimed:
            claimed.add(key)
            results.append(IngestResult(index, key, "created", event=event))
        elif _same_event(event, item):
            # A repeat inside the batch, or a concurrent request that inserted it first.
            results.append(IngestResult(index, key, "duplicate", event=event))
        else:
            results.append(IngestResult(index, key, "rejected", error=_conflict()))
    return results


def ingest_one(session: Session, user_id: int, item: EventInput, *, now: datetime) -> tuple[UsageEvent, bool]:
    """(event, created). Raises the event's error if it was rejected."""
    (result,) = ingest(session, user_id, [item], now=now)
    if result.error is not None:
        raise result.error
    assert result.event is not None
    return result.event, result.status == "created"


# ---------------------------------------------------------------- the customer's usage


@dataclass(frozen=True)
class MeterEstimate:
    meter: Meter
    aggregation: Aggregation
    totals: UsageTotals
    quantity: int
    amount: TieredAmount


@dataclass(frozen=True)
class UsageEstimate:
    period: Period
    estimated_cents: int
    meters: list[MeterEstimate]


def price_meter(meter: Meter, totals: UsageTotals) -> tuple[int, TieredAmount]:
    """(billable quantity, tiered amount) of a meter's usage. Used by the estimate and by the
    invoice run, so the estimate is exactly what the invoice will say for the same events."""
    aggregation: Aggregation = meter.aggregation  # type: ignore[assignment]
    quantity = billable_quantity(aggregation, totals)
    try:
        amount = price_tiers(parse_tiers(meter.tiers), quantity)
    except TierError as exc:  # stored tiers are validated on write; this is a data error
        raise AppError("meter_tiers_invalid", f"Meter {meter.key}: {exc.message}", status=500) from exc
    return quantity, amount


def current_usage(session: Session, user_id: int, *, now: datetime) -> UsageEstimate:
    """The current calendar month (UTC): usage per meter and the charge the tiers give it.

    Counts every event the next invoice will contain: this month's, plus late events from an
    already billed month (they're billed with this one). Every active meter is listed, with
    zero usage if the customer hasn't used it; an inactive meter only if it has usage."""
    period = period_containing(now)
    usage = {u.meter_id: u.totals for u in repo.unbilled_usage(session, user_id, before=period.end)}
    meters = {m.id: m for m in repo.active_meters(session)}
    missing = [mid for mid in usage if mid not in meters]
    meters.update(repo.meters_by_id(session, missing) if missing else {})

    estimates: list[MeterEstimate] = []
    for meter in sorted(meters.values(), key=lambda m: m.key):
        totals = usage.get(meter.id, UsageTotals())
        quantity, amount = price_meter(meter, totals)
        estimates.append(MeterEstimate(meter, meter.aggregation, totals, quantity, amount))  # type: ignore[arg-type]
    return UsageEstimate(period, sum(e.amount.amount_cents for e in estimates), estimates)
