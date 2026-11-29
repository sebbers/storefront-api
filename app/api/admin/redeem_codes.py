"""Admin redeem codes: generate a batch for a price, list with redeemed status, CSV export.
Every route requires an admin; generation and export write audit rows."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.admin.discounts import after_id
from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.pagination import clamp_limit, encode_cursor
from app.schemas.common import ErrorResponse, Page
from app.schemas.promotions import RedeemBatchIn, RedeemBatchOut, RedeemCodeOut
from app.services import redemptions as service

router = APIRouter(prefix="/admin/redeem-codes", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}


@router.post(
    "/batches",
    operation_id="createRedeemCodeBatch",
    response_model=RedeemBatchOut,
    status_code=status.HTTP_201_CREATED,
    responses={
        **ERRORS,
        409: {"model": ErrorResponse, "description": "batch_price_mismatch"},
        422: {"model": ErrorResponse, "description": "price_not_available, invalid_request"},
    },
)
def create_batch(body: RedeemBatchIn, db: DB, user: Admin, clock: ClockDep) -> RedeemBatchOut:
    """Generate `count` (up to 10,000) unguessable single-use codes for a price under a batch
    label. Adding to an existing label is allowed for the same price only."""
    batch = service.create_batch(
        db, price_id=body.price_id, count=body.count, batch=body.batch, actor_id=actor_id(user), now=clock.now()
    )
    return RedeemBatchOut(
        batch=batch.batch,
        price_id=batch.price_id,
        product_name=batch.product_name,
        count=len(batch.codes),
        codes=batch.codes,
    )


@router.get("", operation_id="listRedeemCodes", response_model=Page[RedeemCodeOut], responses=ERRORS)
def list_codes(
    db: DB,
    batch: Annotated[str | None, Query(max_length=100)] = None,
    redeemed: Annotated[bool | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[RedeemCodeOut]:
    """Codes newest first, optionally one batch and redeemed or not."""
    n = clamp_limit(limit)
    rows = service.list_codes(db, batch=batch, redeemed=redeemed, after_id=after_id(after), limit=n + 1)
    page = rows[:n]
    items = [
        RedeemCodeOut(
            id=c.id,
            code=c.code,
            batch=c.batch,
            price_id=c.price_id,
            product_id=c.product_id,
            product_name=c.product_name,
            redeemed=c.redeemed_at is not None,
            redeemed_by=c.redeemed_by,
            redeemed_by_email=c.redeemed_by_email,
            redeemed_at=c.redeemed_at,
            order_number=c.order_number,
            created_at=c.created_at,
        )
        for c in page
    ]
    return Page[RedeemCodeOut](items=items, next_cursor=encode_cursor(page[-1].id) if len(rows) > n else None)


@router.get(
    "/export",
    operation_id="exportRedeemCodes",
    response_class=Response,
    responses={
        200: {"content": {"text/csv": {"schema": {"type": "string"}}}, "description": "One row per code"},
        **ERRORS,
        404: {"model": ErrorResponse, "description": "batch_not_found"},
    },
)
def export_codes(batch: Annotated[str, Query(min_length=1, max_length=100)], db: DB, user: Admin) -> Response:
    """Every code of a batch as CSV (code, batch, price, status, who redeemed it, order)."""
    body = service.export_csv(db, batch=batch, actor_id=actor_id(user))
    filename = "".join(c if c.isalnum() or c in "-_" else "_" for c in batch)[:60] or "batch"
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="redeem-codes-{filename}.csv"'},
    )
