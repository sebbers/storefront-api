"""Usage ingestion for the logged-in customer: one event, or a batch of up to 500.

Idempotent on the client's `idempotency_key` (unique per customer): a new event is 201, the
same event sent again returns the stored one with 200, and the same key with a different
payload is 409 `idempotency_key_conflict`. See app/services/usage.py.
"""

from typing import Any

from fastapi import APIRouter, Response, status

from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.repositories.usage import UsageEvent
from app.schemas.common import ErrorResponse
from app.schemas.usage import (
    UsageBatchError,
    UsageBatchIn,
    UsageBatchOut,
    UsageBatchResult,
    UsageEventIn,
    UsageEventOut,
)
from app.services import usage as service

router = APIRouter(prefix="/usage", tags=["usage"])

_AUTH: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}}


def event_out(e: UsageEvent) -> UsageEventOut:
    return UsageEventOut(
        id=e.id,
        meter_key=e.meter_key,
        quantity=e.quantity,
        occurred_at=e.occurred_at,
        idempotency_key=e.idempotency_key,
        billed=e.invoice_id is not None,
        created_at=e.created_at,
    )


def _input(body: UsageEventIn) -> service.EventInput:
    return service.EventInput(body.meter_key, body.quantity, body.occurred_at, body.idempotency_key)


@router.post(
    "/events",
    operation_id="recordUsageEvent",
    response_model=UsageEventOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        **_AUTH,
        200: {"model": UsageEventOut, "description": "Duplicate: the event stored under this key"},
        404: {"model": ErrorResponse, "description": "meter_not_found: unknown or inactive meter"},
        409: {"model": ErrorResponse, "description": "idempotency_key_conflict"},
        422: {"model": ErrorResponse, "description": "occurred_at_in_future, occurred_at_too_old, invalid_request"},
    },
)
def record_event(body: UsageEventIn, response: Response, db: DB, user: User, clock: ClockDep) -> UsageEventOut:
    """Record usage of a meter. Safe to retry with the same idempotency_key."""
    event, created = service.ingest_one(db, user.id, _input(body), now=clock.now())
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return event_out(event)


@router.post(
    "/events/batch",
    operation_id="recordUsageEvents",
    response_model=UsageBatchOut,
    responses={**_AUTH, 422: {"model": ErrorResponse, "description": "Malformed body or more than 500 events"}},
)
def record_events(body: UsageBatchIn, db: DB, user: User, clock: ClockDep) -> UsageBatchOut:
    """Up to 500 events in one request. Each one is created, a duplicate, or rejected with the
    error the single-event endpoint would have given; rejected events don't stop the others."""
    results = service.ingest(db, user.id, [_input(e) for e in body.events], now=clock.now())
    out = [
        UsageBatchResult(
            index=r.index,
            idempotency_key=r.idempotency_key,
            status=r.status,
            event=event_out(r.event) if r.event is not None else None,
            error=UsageBatchError(code=r.error.code, message=r.error.message, field=r.error.field)
            if r.error is not None
            else None,
        )
        for r in results
    ]
    return UsageBatchOut(
        created=sum(1 for r in results if r.status == "created"),
        duplicates=sum(1 for r in results if r.status == "duplicate"),
        rejected=sum(1 for r in results if r.status == "rejected"),
        results=out,
    )
