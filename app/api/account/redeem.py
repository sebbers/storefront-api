"""Redeem a single-use code: POST /account/redeem (idempotent)."""

from typing import Annotated

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.ratelimit import rate_limit
from app.schemas.common import ErrorResponse
from app.schemas.promotions import RedeemIn, RedeemOut
from app.services import redemptions as service

router = APIRouter(prefix="/account/redeem", tags=["account"])


@router.post(
    "",
    operation_id="redeemCode",
    status_code=201,
    response_model=RedeemOut,
    responses={
        400: {"model": ErrorResponse, "description": "idempotency_key_required"},
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse, "description": "code_not_found"},
        409: {
            "model": ErrorResponse,
            "description": "code_already_redeemed, already_subscribed, request_in_progress",
        },
        422: {"model": ErrorResponse, "description": "idempotency_key_reused, idempotency_key_invalid"},
        429: {"model": ErrorResponse},
    },
    dependencies=[rate_limit("redeem", 10, 60)],
)
def redeem(
    body: RedeemIn,
    db: DB,
    user: User,
    clock: ClockDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Claim a code and receive what it grants as a paid $0 order (license keys, downloads, or a
    subscription). Retrying with the same Idempotency-Key returns the same order (header
    Idempotent-Replayed: true on a replay). Codes ignore case, spaces and dashes."""
    result = service.redeem(db, user, code=body.code, idempotency_key=idempotency_key, now=clock.now())
    content = RedeemOut.model_validate(result.body).model_dump(mode="json")
    headers = {"Idempotent-Replayed": "true"} if result.replayed else None
    return JSONResponse(content, status_code=result.status_code, headers=headers)
