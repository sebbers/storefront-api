"""Account payment methods: list, add through a SetupIntent, choose the default, remove."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Response, status

from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.payments import ProviderDep
from app.repositories.payment_methods import PaymentMethod
from app.schemas.common import ErrorResponse
from app.schemas.subscriptions import PaymentMethodIn, PaymentMethodOut, SetupIntentOut
from app.services import payment_methods as service

router = APIRouter(prefix="/account/payment-methods", tags=["account"])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 502: {"model": ErrorResponse}}
NOT_FOUND: dict[int | str, dict[str, Any]] = {**ERRORS, 404: {"model": ErrorResponse}}
CONFLICT: dict[int | str, dict[str, Any]] = {**NOT_FOUND, 409: {"model": ErrorResponse}}


def _out(pm: PaymentMethod) -> PaymentMethodOut:
    return PaymentMethodOut(
        id=pm.id,
        brand=pm.brand,
        last4=pm.last4,
        exp_month=pm.exp_month,
        exp_year=pm.exp_year,
        is_default=pm.is_default,
        created_at=pm.created_at,
    )


@router.get("", operation_id="listPaymentMethods", response_model=list[PaymentMethodOut], responses=ERRORS)
def list_payment_methods(db: DB, user: User) -> list[PaymentMethodOut]:
    """Saved cards, the default first."""
    return [_out(pm) for pm in service.list_methods(db, user.id)]


@router.post(
    "/setup-intent",
    operation_id="createSetupIntent",
    response_model=SetupIntentOut,
    status_code=status.HTTP_201_CREATED,
    responses=ERRORS,
)
def create_setup_intent(
    db: DB,
    user: User,
    provider: ProviderDep,
    idempotency_key: Annotated[str | None, Header(max_length=255)] = None,
) -> SetupIntentOut:
    """Start adding a card: confirm the returned client_secret in the browser, then POST the
    resulting payment method id to /account/payment-methods. Send an Idempotency-Key to get
    the same SetupIntent back on a retry."""
    intent = service.create_setup_intent(db, provider, user.id, request_key=idempotency_key or uuid.uuid4().hex)
    return SetupIntentOut(setup_intent_id=intent.id, client_secret=intent.client_secret)


@router.post(
    "",
    operation_id="addPaymentMethod",
    response_model=PaymentMethodOut,
    status_code=status.HTTP_201_CREATED,
    responses={**CONFLICT, 422: {"model": ErrorResponse}},
)
def add_payment_method(
    body: PaymentMethodIn, db: DB, user: User, provider: ProviderDep, clock: ClockDep
) -> PaymentMethodOut:
    """Save the card the browser confirmed. The first card becomes the default. 409
    `payment_method_taken` if another account saved it; 422 `payment_method_not_yours` if the
    provider says it isn't attached to your customer (it didn't come from your SetupIntent)."""
    return _out(service.add(db, provider, user.id, body.provider_payment_method_id, now=clock.now()))


@router.post(
    "/{payment_method_id}/default",
    operation_id="setDefaultPaymentMethod",
    response_model=PaymentMethodOut,
    responses=NOT_FOUND,
)
def set_default_payment_method(payment_method_id: int, db: DB, user: User) -> PaymentMethodOut:
    return _out(service.set_default(db, user.id, payment_method_id))


@router.delete(
    "/{payment_method_id}",
    operation_id="deletePaymentMethod",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=CONFLICT,
)
def delete_payment_method(
    payment_method_id: int, db: DB, user: User, provider: ProviderDep, clock: ClockDep
) -> Response:
    """Remove a card. Subscriptions on it move to your other card; 409 `payment_method_in_use`
    if a live subscription uses it and it's your only card."""
    service.remove(db, provider, user.id, payment_method_id, now=clock.now())
    return Response(status_code=status.HTTP_204_NO_CONTENT)
