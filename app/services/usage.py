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
from typing import Any, Literal

from sqlalchemy.orm import Session

from app import audit
from app.domain.tiers import (
    Aggregation,
    MeterCharge,
    MonthUsage,
    Period,
    TierError,
    parse_tiers,
    period_containing,
    price_usage,
    tiers_to_json,
)
from app.errors import AppError, Conflict, NotFound
from app.repositories import usage as repo
from app.repositories.usage import Meter, MeterMonthUsage, NewEvent, UsageEvent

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
    charge: MeterCharge


@dataclass(frozen=True)
class UsageEstimate:
    period: Period
    estimated_cents: int
    meters: list[MeterEstimate]


def price_meter(meter: Meter, months: list[MonthUsage]) -> MeterCharge:
    """A meter's usage priced month by month with its tiers (app.domain.tiers.price_usage).
    Used by the estimate and by the invoice run, so the estimate is exactly what the invoice
    will say for the same events."""
    aggregation: Aggregation = meter.aggregation  # type: ignore[assignment]
    try:
        tiers = parse_tiers(meter.tiers)
    except TierError as exc:  # stored tiers are validated on write; this is a data error
        raise AppError("meter_tiers_invalid", f"Meter {meter.key}: {exc.message}", status=500) from exc
    try:
        return price_usage(tiers, aggregation, months)
    except TierError as exc:
        raise AppError(exc.code, f"Meter {meter.key}: {exc.message}", status=500) from exc


def months_with_billed(
    session: Session, user_id: int, usage: list[MeterMonthUsage], *, exclude_invoice_id: int | None
) -> dict[int, list[MonthUsage]]:
    """Per meter, its months of `usage` together with what earlier invoices already billed for
    each of those months (only late events have any)."""
    billed = repo.billed_usage(
        session,
        user_id,
        meter_ids=sorted({u.meter_id for u in usage}),
        periods=sorted({u.period for u in usage}),
        exclude_invoice_id=exclude_invoice_id,
    )
    by_meter: dict[int, list[MonthUsage]] = {}
    for u in usage:
        months = by_meter.setdefault(u.meter_id, [])
        if (u.meter_id, u.period) in billed:
            months.append(MonthUsage(u.period, u.totals, billed[(u.meter_id, u.period)]))
        else:
            months.append(MonthUsage(u.period, u.totals))
    return by_meter


def current_usage(session: Session, user_id: int, *, now: datetime) -> UsageEstimate:
    """The current calendar month (UTC): usage per meter and the charge the tiers give it.

    Counts every event the next invoice will contain: this month's, plus late or carried
    forward events from earlier months, each month priced on its own the way the invoice will
    price it. Every active meter is listed, with zero usage if the customer hasn't used it; an
    inactive meter only if it has usage."""
    period = period_containing(now)
    usage = months_with_billed(
        session, user_id, repo.unbilled_usage(session, user_id, before=period.end), exclude_invoice_id=None
    )
    meters = {m.id: m for m in repo.active_meters(session)}
    missing = [mid for mid in usage if mid not in meters]
    meters.update(repo.meters_by_id(session, missing) if missing else {})

    estimates: list[MeterEstimate] = []
    for meter in sorted(meters.values(), key=lambda m: m.key):
        charge = price_meter(meter, usage.get(meter.id, []))
        estimates.append(MeterEstimate(meter, meter.aggregation, charge))  # type: ignore[arg-type]
    return UsageEstimate(period, sum(e.charge.amount_cents for e in estimates), estimates)


# ---------------------------------------------------------------- admin: meters
#
# Tiers are validated (app.domain.tiers.parse_tiers) and stored sorted. The key is immutable:
# clients report usage by key, so renaming it would silently orphan their integration.
# Changing tiers or aggregation applies to every event not yet invoiced: the invoice run
# prices with the meter as it is at run time (docs/decisions/0005-usage-billing.md).


def _meter_snapshot(m: Meter) -> dict[str, Any]:
    return {
        "product_id": m.product_id,
        "key": m.key,
        "name": m.name,
        "unit": m.unit,
        "aggregation": m.aggregation,
        "tiers": m.tiers,
        "active": m.active,
    }


def _valid_tiers(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        return tiers_to_json(parse_tiers(raw))
    except TierError as exc:
        raise AppError(exc.code, exc.message, field="tiers", status=422) from exc


def _check_product(session: Session, product_id: int) -> None:
    """The product must exist and deliver nothing on payment: an invoice order's items point at
    the meter's product, and paying an order fulfils what its products deliver, so a product
    with license keys or a download would hand them out for paying a usage bill."""
    delivery = repo.product_delivery(session, product_id)
    if delivery is None:
        raise AppError("product_not_found", "Product not found", field="product_id", status=422)
    if delivery.delivers_license_key or delivery.download_url:
        raise AppError(
            "product_not_meterable",
            "A meter's product can't deliver license keys or a download: paying a usage invoice would deliver them",
            field="product_id",
            status=422,
        )


def get_meter(session: Session, meter_id: int) -> Meter:
    meter = repo.get_meter(session, meter_id)
    if meter is None:
        raise NotFound("meter")
    return meter


def list_meters(
    session: Session, *, active: bool | None, after_id: int | None, limit: int
) -> tuple[list[Meter], int | None]:
    rows = repo.list_meters(session, active=active, after_id=after_id, limit=limit + 1)
    return rows[:limit], (rows[limit - 1].id if len(rows) > limit else None)


def create_meter(
    session: Session,
    *,
    product_id: int,
    key: str,
    name: str,
    unit: str,
    aggregation: str,
    tiers: list[dict[str, Any]],
    active: bool,
    actor_id: int | None,
) -> Meter:
    stored_tiers = _valid_tiers(tiers)
    _check_product(session, product_id)
    meter_id = repo.insert_meter(
        session,
        product_id=product_id,
        key=key,
        name=name,
        unit=unit,
        aggregation=aggregation,
        tiers=stored_tiers,
        active=active,
    )
    if meter_id is None:
        raise Conflict("meter_key_taken", f"A meter with key '{key}' already exists", field="key")
    meter = get_meter(session, meter_id)
    audit.record(
        session,
        action="meter.create",
        entity_type="meter",
        entity_id=meter.id,
        actor_id=actor_id,
        after=_meter_snapshot(meter),
    )
    session.commit()
    return meter


def update_meter(session: Session, meter_id: int, changes: dict[str, Any], *, actor_id: int | None) -> Meter:
    """`changes` holds only the fields the admin sent."""
    before = repo.get_meter(session, meter_id, for_update=True)
    if before is None:
        raise NotFound("meter")
    if "key" in changes and changes["key"] != before.key:
        raise AppError("meter_key_immutable", "A meter's key can't be changed", field="key", status=422)
    product_id = changes.get("product_id") or before.product_id
    if product_id != before.product_id:
        _check_product(session, product_id)
    tiers = _valid_tiers(changes["tiers"]) if changes.get("tiers") is not None else before.tiers
    repo.update_meter(
        session,
        meter_id,
        product_id=product_id,
        name=changes.get("name") or before.name,
        unit=changes.get("unit") or before.unit,
        aggregation=changes.get("aggregation") or before.aggregation,
        tiers=tiers,
        active=before.active if changes.get("active") is None else bool(changes["active"]),
    )
    after = get_meter(session, meter_id)
    if after != before:
        audit.record(
            session,
            action="meter.update",
            entity_type="meter",
            entity_id=meter_id,
            actor_id=actor_id,
            before=_meter_snapshot(before),
            after=_meter_snapshot(after),
        )
    session.commit()
    return after


def delete_meter(session: Session, meter_id: int, *, actor_id: int | None) -> None:
    """Only a meter that never recorded usage; otherwise deactivate it (409 meter_in_use)."""
    meter = repo.get_meter(session, meter_id, for_update=True)
    if meter is None:
        raise NotFound("meter")
    if repo.meter_in_use(session, meter_id):
        raise Conflict("meter_in_use", "This meter has recorded usage: deactivate it instead")
    repo.delete_meter(session, meter_id)
    audit.record(
        session,
        action="meter.delete",
        entity_type="meter",
        entity_id=meter_id,
        actor_id=actor_id,
        before=_meter_snapshot(meter),
    )
    session.commit()
