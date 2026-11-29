"""Admin tax console: rates with effective date ranges, the address lookup cache, the report.

Every route requires an admin (router-level dependency) and every change is audited in the
service, in the same transaction.
"""

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.schemas.common import ErrorResponse, Page
from app.schemas.tax import TaxLookupOut, TaxRateCreate, TaxRateOut, TaxRateUpdate, TaxReport
from app.services import tax as service

router = APIRouter(prefix="/admin/tax", tags=["admin", "tax"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
INVALID: dict[int | str, dict[str, Any]] = {**ERRORS, 422: {"model": ErrorResponse}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {**INVALID, 404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}}

# ---------------------------------------------------------------- rates


@router.get("/rates", operation_id="listTaxRates", response_model=Page[TaxRateOut], responses=INVALID)
def list_rates(
    db: DB,
    country: Annotated[str | None, Query(min_length=2, max_length=2)] = None,
    region: Annotated[str | None, Query(max_length=100)] = None,
    jurisdiction: Annotated[str | None, Query(max_length=200)] = None,
    active_on: Annotated[date | None, Query(description="Only rates in effect on this date")] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[TaxRateOut]:
    """Rates ordered by country, region, jurisdiction."""
    return service.list_rates(
        db, country=country, region=region, jurisdiction=jurisdiction, active_on=active_on, after=after, limit=limit
    )


@router.post(
    "/rates",
    operation_id="createTaxRate",
    response_model=TaxRateOut,
    status_code=status.HTTP_201_CREATED,
    responses=CONFLICT,
)
def create_rate(body: TaxRateCreate, db: DB, user: Admin) -> TaxRateOut:
    """New rate for `[effective_from, effective_to)`. 409 `tax_rate_overlap` if the jurisdiction
    already has a rate for part of that range; a range starting where another ends is fine."""
    return service.create_rate(db, body, actor_id=actor_id(user))


@router.get("/rates/{rate_id}", operation_id="getTaxRate", response_model=TaxRateOut, responses=NOT_FOUND)
def get_rate(rate_id: int, db: DB) -> TaxRateOut:
    return service.get_rate(db, rate_id)


@router.patch("/rates/{rate_id}", operation_id="updateTaxRate", response_model=TaxRateOut, responses=CONFLICT)
def update_rate(rate_id: int, body: TaxRateUpdate, db: DB, user: Admin) -> TaxRateOut:
    """Change any field, e.g. set `effective_to` to end a rate before adding its successor.
    Existing orders keep the rate they were charged. 409 `tax_rate_overlap` on overlap."""
    return service.update_rate(db, rate_id, body, actor_id=actor_id(user))


@router.delete(
    "/rates/{rate_id}",
    operation_id="deleteTaxRate",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=NOT_FOUND,
)
def delete_rate(rate_id: int, db: DB, user: Admin) -> None:
    service.delete_rate(db, rate_id, actor_id=actor_id(user))


# ---------------------------------------------------------------- lookup cache


@router.get("/lookups", operation_id="listTaxLookups", response_model=Page[TaxLookupOut], responses=INVALID)
def list_lookups(
    db: DB,
    clock: ClockDep,
    jurisdiction: Annotated[str | None, Query(max_length=200)] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[TaxLookupOut]:
    """Cached address lookups from the rate service, newest first."""
    return service.list_lookups(db, jurisdiction=jurisdiction, after=after, limit=limit, now=clock.now())


@router.delete(
    "/lookups/{lookup_id}",
    operation_id="deleteTaxLookup",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=NOT_FOUND,
)
def delete_lookup(lookup_id: int, db: DB, user: Admin) -> None:
    """Forget a cached lookup so the next quote for that address asks again."""
    service.delete_lookup(db, lookup_id, actor_id=actor_id(user))


# ---------------------------------------------------------------- report


@router.get("/report", operation_id="getTaxReport", response_model=TaxReport, responses=INVALID)
def get_report(
    db: DB,
    from_date: Annotated[date, Query(alias="from", description="First day, inclusive (UTC)")],
    to_date: Annotated[date, Query(alias="to", description="Last day, inclusive (UTC)")],
) -> TaxReport:
    """Tax collected by jurisdiction and month from paid orders' line snapshots. Succeeded
    refunds reduce each line's tax in proportion to the share of the order refunded, in the
    month of the original sale."""
    return service.report(db, from_date=from_date, to_date=to_date)
