"""Admin subscriptions: list with filters, detail with history, cancel (now or at period end),
retry payment now. Every route requires an admin (router-level dependency); every change is
audited in the service, in the same transaction."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from app.api.account.subscriptions import subscription_fields
from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories.subscriptions import SubscriptionView
from app.schemas.common import ErrorResponse, Page
from app.schemas.subscriptions import (
    AdminCancelIn,
    AdminSubscriptionDetail,
    AdminSubscriptionOut,
    RenewalOrderOut,
    SubscriptionEventOut,
    SubscriptionStatusName,
)
from app.services import subscriptions as service

router = APIRouter(prefix="/admin/subscriptions", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {**NOT_FOUND, 409: {"model": ErrorResponse}}


def _admin_fields(v: SubscriptionView) -> dict[str, Any]:
    return {
        **subscription_fields(v),
        "user_id": v.sub.user_id,
        "user_email": v.user_email,
        "retry_count": v.sub.retry_count,
        "next_retry_at": v.sub.next_retry_at,
        "discount_id": v.sub.discount_id,
    }


def _detail(d: service.AdminDetail) -> AdminSubscriptionDetail:
    return AdminSubscriptionDetail(
        **_admin_fields(d.view),
        events=[
            SubscriptionEventOut(
                id=e.id,
                from_status=e.from_status,
                to_status=e.to_status,
                reason=e.reason,
                order_id=e.order_id,
                created_at=e.created_at,
            )
            for e in d.events
        ],
        renewal_orders=[
            RenewalOrderOut(
                id=o.id,
                number=o.number,
                status=o.status,
                total_cents=o.total_cents,
                currency=o.currency,
                period_start=o.period_start,
                paid_at=o.paid_at,
                created_at=o.created_at,
            )
            for o in d.orders
        ],
    )


@router.get("", operation_id="listAdminSubscriptions", response_model=Page[AdminSubscriptionOut], responses=ERRORS)
def list_subscriptions(
    db: DB,
    status_filter: Annotated[SubscriptionStatusName | None, Query(alias="status")] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[AdminSubscriptionOut]:
    """Newest first, optionally filtered by status."""
    n = clamp_limit(limit, default=50)
    rows = service.admin_list(db, status=status_filter, after_id=service.parse_after(decode_cursor(after)), limit=n + 1)
    page = rows[:n]
    return Page[AdminSubscriptionOut](
        items=[AdminSubscriptionOut(**_admin_fields(v)) for v in page],
        next_cursor=encode_cursor(page[-1].sub.id) if len(rows) > n else None,
    )


@router.get(
    "/{subscription_id}",
    operation_id="getAdminSubscription",
    response_model=AdminSubscriptionDetail,
    responses=NOT_FOUND,
)
def get_subscription(subscription_id: int, db: DB) -> AdminSubscriptionDetail:
    """A subscription with its full status history and renewal orders."""
    return _detail(service.admin_detail(db, subscription_id))


@router.post(
    "/{subscription_id}/cancel",
    operation_id="cancelAdminSubscription",
    response_model=AdminSubscriptionDetail,
    responses=CONFLICT,
)
def cancel_subscription(
    subscription_id: int, body: AdminCancelIn, db: DB, user: Admin, clock: ClockDep
) -> AdminSubscriptionDetail:
    """`at_period_end: true` stops renewal at the period end; `false` ends it now (no refund:
    refund the last order separately if needed). 409 `subscription_ended` if already ended."""
    return _detail(
        service.admin_cancel(db, actor_id(user), subscription_id, at_period_end=body.at_period_end, now=clock.now())
    )


@router.post(
    "/{subscription_id}/retry",
    operation_id="retryAdminSubscription",
    response_model=AdminSubscriptionDetail,
    status_code=status.HTTP_202_ACCEPTED,
    responses=CONFLICT,
)
def retry_subscription(subscription_id: int, db: DB, user: Admin, clock: ClockDep) -> AdminSubscriptionDetail:
    """Queue an immediate payment retry for a past-due subscription (409
    `subscription_not_past_due` otherwise). The worker charges it within seconds."""
    return _detail(service.admin_retry(db, actor_id(user), subscription_id, now=clock.now()))
