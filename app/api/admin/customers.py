"""Admin customers: search, detail, sign out everywhere, grant a product."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, status

from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.schemas.admin_ops import AdminCustomerDetail, AdminCustomerSummary, AdminOrderDetail, GrantIn, SessionsRevoked
from app.schemas.common import ErrorResponse, Page
from app.services import admin_ops as service

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}


@router.get(
    "/customers",
    operation_id="listAdminCustomers",
    response_model=Page[AdminCustomerSummary],
    responses={**ERRORS, 400: {"model": ErrorResponse}},
)
def list_customers(
    db: DB,
    q: Annotated[str | None, Query(description="Search email and name (substring or fuzzy)", max_length=200)] = None,
    role: Annotated[Literal["customer", "admin"] | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AdminCustomerSummary]:
    """Every account, newest first, with its order count and net spend."""
    return service.list_customers(db, q=q, role=role, after=after, limit=limit)


@router.get(
    "/customers/{customer_id}",
    operation_id="getAdminCustomer",
    response_model=AdminCustomerDetail,
    responses=NOT_FOUND,
)
def get_customer(customer_id: int, db: DB, clock: ClockDep) -> AdminCustomerDetail:
    """Recent orders, subscriptions, live sessions and saved payment methods."""
    return service.get_customer(db, customer_id, now=clock.now())


@router.post(
    "/customers/{customer_id}/sessions/revoke",
    operation_id="revokeCustomerSessions",
    response_model=SessionsRevoked,
    responses=NOT_FOUND,
)
def revoke_sessions(customer_id: int, db: DB, user: Admin, clock: ClockDep) -> SessionsRevoked:
    """Sign the customer out of every device. Idempotent."""
    return service.revoke_sessions(db, customer_id, actor_id=actor_id(user), now=clock.now())


@router.post(
    "/customers/{customer_id}/grant",
    operation_id="grantCustomerProduct",
    response_model=AdminOrderDetail,
    status_code=status.HTTP_201_CREATED,
    responses={
        **NOT_FOUND,
        400: {"model": ErrorResponse, "description": "idempotency_key_invalid"},
        409: {
            "model": ErrorResponse,
            "description": "subscription_exists, price_inactive, recurring_grant_unsupported, request_in_progress",
        },
        422: {"model": ErrorResponse, "description": "idempotency_key_reused, invalid_request"},
    },
)
def grant_product(
    customer_id: int,
    body: GrantIn,
    db: DB,
    user: Admin,
    clock: ClockDep,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", description="Optional: a retry returns the same order")
    ] = None,
) -> AdminOrderDetail:
    """Give the customer a product at no charge: a paid 0-total `redemption` order, fulfilled
    like a purchase (license keys, downloads, subscription for a recurring price). Only an
    active price of an active product can be granted; a recurring grant is refused with
    recurring_grant_unsupported while nothing starts its subscription."""
    return service.grant_product(
        db,
        customer_id,
        body.price_id,
        actor_id=actor_id(user),
        actor_scope=f"admin:{user.id}",
        now=clock.now(),
        idempotency_key=idempotency_key,
    )
