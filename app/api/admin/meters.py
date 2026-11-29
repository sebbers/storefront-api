"""Admin: usage meters. Tiers are validated and stored sorted; the key is immutable. Every
change is audited in the service, in the same transaction."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.auth.deps import Admin, actor_id, require_admin
from app.deps import DB
from app.errors import AppError
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories.usage import Meter
from app.schemas.common import ErrorResponse, Page
from app.schemas.usage import MeterCreate, MeterOut, MeterUpdate, TierOut
from app.services import usage as service

router = APIRouter(prefix="/admin/meters", tags=["admin", "usage"], dependencies=[Depends(require_admin)])

_ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {**_ERRORS, 404: {"model": ErrorResponse}}
_INVALID: dict[int | str, dict[str, Any]] = {**_NOT_FOUND, 409: {"model": ErrorResponse}, 422: {"model": ErrorResponse}}


def meter_out(m: Meter) -> MeterOut:
    return MeterOut(
        id=m.id,
        product_id=m.product_id,
        product_name=m.product_name,
        key=m.key,
        name=m.name,
        unit=m.unit,
        aggregation=m.aggregation,
        tiers=[TierOut.model_validate(t) for t in m.tiers],
        active=m.active,
        created_at=m.created_at,
    )


def _after_id(cursor: str | None) -> int | None:
    values = decode_cursor(cursor)
    if values is None:
        return None
    try:
        return int(values[0])
    except (ValueError, TypeError, IndexError) as exc:
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after") from exc


@router.get("", operation_id="adminListMeters", response_model=Page[MeterOut], responses=_ERRORS)
def list_meters(
    db: DB,
    active: Annotated[bool | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[MeterOut]:
    """Oldest first."""
    rows, next_id = service.list_meters(db, active=active, after_id=_after_id(after), limit=clamp_limit(limit))
    return Page[MeterOut](
        items=[meter_out(m) for m in rows], next_cursor=encode_cursor(next_id) if next_id is not None else None
    )


@router.post(
    "",
    operation_id="adminCreateMeter",
    response_model=MeterOut,
    status_code=status.HTTP_201_CREATED,
    responses=_INVALID,
)
def create_meter(body: MeterCreate, db: DB, admin: Admin) -> MeterOut:
    """409 `meter_key_taken`; 422 for invalid tiers (`tiers_not_ascending`, `tiers_not_open_ended`, ...)
    or an unknown product."""
    meter = service.create_meter(
        db,
        product_id=body.product_id,
        key=body.key,
        name=body.name,
        unit=body.unit,
        aggregation=body.aggregation,
        tiers=[t.model_dump() for t in body.tiers],
        active=body.active,
        actor_id=actor_id(admin),
    )
    return meter_out(meter)


@router.get("/{meter_id}", operation_id="adminGetMeter", response_model=MeterOut, responses=_NOT_FOUND)
def get_meter(meter_id: int, db: DB) -> MeterOut:
    return meter_out(service.get_meter(db, meter_id))


@router.patch("/{meter_id}", operation_id="adminUpdateMeter", response_model=MeterOut, responses=_INVALID)
def update_meter(meter_id: int, body: MeterUpdate, db: DB, admin: Admin) -> MeterOut:
    """Change any field but `key` (422 `meter_key_immutable`). New tiers or aggregation apply
    to all usage not yet invoiced."""
    changes = body.model_dump(exclude_unset=True)
    if body.tiers is not None:
        changes["tiers"] = [t.model_dump() for t in body.tiers]
    return meter_out(service.update_meter(db, meter_id, changes, actor_id=actor_id(admin)))


@router.delete(
    "/{meter_id}",
    operation_id="adminDeleteMeter",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={**_NOT_FOUND, 409: {"model": ErrorResponse}},
)
def delete_meter(meter_id: int, db: DB, admin: Admin) -> Response:
    """Only a meter that never recorded usage (409 `meter_in_use`: deactivate it instead)."""
    service.delete_meter(db, meter_id, actor_id=actor_id(admin))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
