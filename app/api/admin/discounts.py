"""Admin discounts: CRUD, product scope, deactivate, redemption list.

Every route requires an admin (router-level dependency), and every change writes an audit row
in the service, in the same transaction. Validation mirrors the discounts CHECK constraints so
a bad definition is a clean 422 naming the field, never a database error.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.errors import AppError
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.schemas.common import ErrorResponse, Page
from app.schemas.promotions import (
    DiscountCreate,
    DiscountOut,
    DiscountProductsIn,
    DiscountRedemptionOut,
    DiscountUpdate,
)
from app.services import discounts as service

router = APIRouter(prefix="/admin/discounts", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}
INVALID: dict[int | str, dict[str, Any]] = {**NOT_FOUND, 422: {"model": ErrorResponse}}


def after_id(cursor: str | None) -> int | None:
    values = decode_cursor(cursor)
    if values is None:
        return None
    if len(values) != 1 or not isinstance(values[0], int) or isinstance(values[0], bool):
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after")
    return values[0]


def discount_out(view: service.DiscountView) -> DiscountOut:
    d = view.discount
    return DiscountOut(
        id=d.id,
        code=d.code,
        kind=d.kind,
        percent_off=d.percent_off,
        amount_off_cents=d.amount_off_cents,
        starts_at=d.starts_at,
        ends_at=d.ends_at,
        max_redemptions=d.max_redemptions,
        redemption_count=d.redemption_count,
        per_customer_limit=d.per_customer_limit,
        min_subtotal_cents=d.min_subtotal_cents,
        duration=d.duration,
        duration_periods=d.duration_periods,
        active=d.active,
        product_ids=view.product_ids,
        created_at=d.created_at,
        updated_at=d.updated_at,
    )


@router.get("", operation_id="listDiscounts", response_model=Page[DiscountOut], responses=ERRORS)
def list_discounts(
    db: DB,
    q: Annotated[str | None, Query(description="Part of the code", max_length=64)] = None,
    active: Annotated[bool | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[DiscountOut]:
    """Every discount, newest first."""
    n = clamp_limit(limit)
    rows = service.list_discounts(db, q=q.strip() if q else None, active=active, after_id=after_id(after), limit=n + 1)
    page = rows[:n]
    next_cursor = encode_cursor(page[-1].discount.id) if len(rows) > n else None
    return Page[DiscountOut](items=[discount_out(v) for v in page], next_cursor=next_cursor)


@router.post(
    "",
    operation_id="createDiscount",
    response_model=DiscountOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        **ERRORS,
        409: {"model": ErrorResponse, "description": "discount_code_taken"},
        422: {"model": ErrorResponse},
    },
)
def create_discount(body: DiscountCreate, db: DB, user: Admin, clock: ClockDep) -> DiscountOut:
    """New discount. 422 `invalid_discount` (with the field) when the definition is inconsistent,
    e.g. a percent discount without percent_off or ends_at before starts_at."""
    fields = body.model_dump(exclude={"product_ids"})
    view = service.create_discount(db, fields, product_ids=body.product_ids, actor_id=actor_id(user), now=clock.now())
    return discount_out(view)


@router.get("/{discount_id}", operation_id="getDiscount", response_model=DiscountOut, responses=NOT_FOUND)
def get_discount(discount_id: int, db: DB) -> DiscountOut:
    return discount_out(service.get_discount(db, discount_id))


@router.patch(
    "/{discount_id}",
    operation_id="updateDiscount",
    response_model=DiscountOut,
    responses={**INVALID, 409: {"model": ErrorResponse, "description": "discount_code_taken"}},
)
def update_discount(discount_id: int, body: DiscountUpdate, db: DB, user: Admin, clock: ClockDep) -> DiscountOut:
    """Change any of the fields sent (null clears an optional one). Switching kind clears the
    other kind's amount. max_redemptions can't go below the redemptions so far."""
    changes = body.model_dump(exclude_unset=True)
    return discount_out(service.update_discount(db, discount_id, changes, actor_id=actor_id(user), now=clock.now()))


@router.put(
    "/{discount_id}/products",
    operation_id="setDiscountProducts",
    response_model=DiscountOut,
    responses=INVALID,
)
def set_products(discount_id: int, body: DiscountProductsIn, db: DB, user: Admin) -> DiscountOut:
    """Replace the product scope. An empty list makes the discount apply to every product."""
    return discount_out(service.set_products(db, discount_id, body.product_ids, actor_id=actor_id(user)))


@router.post(
    "/{discount_id}/deactivate", operation_id="deactivateDiscount", response_model=DiscountOut, responses=NOT_FOUND
)
def deactivate_discount(discount_id: int, db: DB, user: Admin, clock: ClockDep) -> DiscountOut:
    """Stop accepting the code. Idempotent. Orders already placed keep their discount."""
    return discount_out(service.deactivate_discount(db, discount_id, actor_id=actor_id(user), now=clock.now()))


@router.delete(
    "/{discount_id}",
    operation_id="deleteDiscount",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={**NOT_FOUND, 409: {"model": ErrorResponse, "description": "discount_in_use: deactivate it instead"}},
)
def delete_discount(discount_id: int, db: DB, user: Admin) -> Response:
    """Delete a discount nothing has used yet."""
    service.delete_discount(db, discount_id, actor_id=actor_id(user))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{discount_id}/redemptions",
    operation_id="listDiscountRedemptions",
    response_model=Page[DiscountRedemptionOut],
    responses=NOT_FOUND,
)
def list_redemptions(
    discount_id: int,
    db: DB,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[DiscountRedemptionOut]:
    """Who redeemed it and on which order, newest first."""
    n = clamp_limit(limit)
    rows = service.list_redemptions(db, discount_id, after_id=after_id(after), limit=n + 1)
    page = rows[:n]
    items = [
        DiscountRedemptionOut(
            id=r.id,
            user_id=r.user_id,
            user_email=r.user_email,
            order_id=r.order_id,
            order_number=r.order_number,
            created_at=r.created_at,
        )
        for r in page
    ]
    return Page[DiscountRedemptionOut](items=items, next_cursor=encode_cursor(page[-1].id) if len(rows) > n else None)
