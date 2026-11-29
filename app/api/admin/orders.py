"""Admin order search and detail. Router-level admin dependency: no route can forget it."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.auth.deps import require_admin
from app.deps import DB
from app.schemas.admin_ops import AdminOrderDetail, AdminOrderSummary, OrderKind, OrderSort, OrderStatus, SortDirection
from app.schemas.common import ErrorResponse, Page
from app.services import admin_ops as service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}


@router.get(
    "/orders",
    operation_id="listAdminOrders",
    response_model=Page[AdminOrderSummary],
    responses={**ERRORS, 400: {"model": ErrorResponse, "description": "invalid_cursor, relevance_needs_query"}},
)
def list_orders(
    db: DB,
    q: Annotated[
        str | None,
        Query(description="Search order number, customer email and name (substring or fuzzy)", max_length=200),
    ] = None,
    status: Annotated[OrderStatus | None, Query()] = None,
    kind: Annotated[OrderKind | None, Query()] = None,
    customer_id: Annotated[int | None, Query(description="Only this customer's orders")] = None,
    from_: Annotated[datetime | None, Query(alias="from", description="Created at or after (UTC if no offset)")] = None,
    to: Annotated[datetime | None, Query(description="Created before (UTC if no offset)")] = None,
    sort: Annotated[OrderSort, Query(description="relevance needs q")] = "created_at",
    direction: Annotated[SortDirection, Query()] = "desc",
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AdminOrderSummary]:
    """Orders, newest first by default. Keyset pagination on (sort key, id): a cursor only
    continues the same sort and direction."""
    return service.list_orders(
        db,
        q=q,
        status=status,
        kind=kind,
        customer_id=customer_id,
        created_from=from_,
        created_to=to,
        sort=sort,
        direction=direction,
        after=after,
        limit=limit,
    )


@router.get(
    "/orders/{order_id}",
    operation_id="getAdminOrder",
    response_model=AdminOrderDetail,
    responses={**ERRORS, 404: {"model": ErrorResponse}},
)
def get_order(order_id: int, db: DB) -> AdminOrderDetail:
    """Items, payments, refunds, license keys (revoked included), the customer, and a timeline
    merged from the audit log, payments, refunds and the provider's webhook events."""
    return service.get_order(db, order_id)
