"""Dev-only: complete a payment without Stripe. Mounted only when settings.payment_provider is
"fake" and settings.env is not "prod" (`router` is None otherwise, and route discovery skips
it), so the demo works end to end with no Stripe keys.

Each route builds the signed FakeProvider event Stripe would send once the customer finished
in the browser (payment_intent.succeeded / payment_intent.payment_failed for the order's
payment intent, setup_intent.succeeded for a free trial's SetupIntent), feeds it through the
normal webhook path (verify, store, enqueue process_webhook) and then runs that job inline, so
the order is paid (or failed) when the call returns. The queued job, when a worker reaches it,
finds the event processed and does nothing (C1)."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.auth.deps import User
from app.clock import ClockDep
from app.config import Settings, get_settings
from app.deps import DB
from app.errors import AppError
from app.jobs.registry import get_handler
from app.payments import ProviderDep
from app.payments.fake import FakeProvider
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.schemas.common import ErrorResponse
from app.services import webhooks as webhook_service


class FakePaymentOut(BaseModel):
    order_number: str
    order_status: Literal["pending", "paid", "failed", "canceled", "partially_refunded", "refunded"]
    event_id: str
    event_type: str
    duplicate: bool


def enabled(settings: Settings) -> bool:
    return settings.payment_provider == "fake" and settings.env != "prod"


def _fake(provider: object) -> FakeProvider:
    if not isinstance(provider, FakeProvider):
        raise AppError("not_available", "Fake payments need the fake payment provider", status=404)
    return provider


def _simulate(
    db: DB, user_id: int, provider: object, clock: ClockDep, number: str, action: webhook_service.FakeAction
) -> FakePaymentOut:
    fake = _fake(provider)
    event_type, obj = webhook_service.fake_event_for_order(db, fake, user_id=user_id, number=number, action=action)
    body, signature = fake.signed_event(event_type, obj)
    event = fake.parse_webhook(body, signature)  # exactly what POST /webhooks/stripe verifies
    created = webhook_service.receive(db, provider="stripe", event=event)
    row_id = payments_repo.event_row_id(db, provider="stripe", event_id=event.id)
    handler = get_handler("process_webhook")
    assert row_id is not None and handler is not None
    handler(db, {"webhook_event_id": row_id}, clock)  # the job, inline
    db.commit()
    order = orders_repo.find_for_user(db, number, user_id)
    assert order is not None
    return FakePaymentOut(
        order_number=order.number,
        order_status=order.status,
        event_id=event.id,
        event_type=event_type,
        duplicate=not created,
    )


def build_router(settings: Settings) -> APIRouter | None:
    if not enabled(settings):
        return None
    dev = APIRouter(prefix="/dev/fake-payments", tags=["dev"])
    responses: dict[int | str, dict[str, object]] = {
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
    }

    @dev.post(
        "/{order_number}/succeed",
        operation_id="devSucceedFakePayment",
        response_model=FakePaymentOut,
        responses=responses,
    )
    def succeed(order_number: str, db: DB, user: User, provider: ProviderDep, clock: ClockDep) -> FakePaymentOut:
        """The customer's card payment for their order succeeded (payment_intent.succeeded)."""
        return _simulate(db, user.id, provider, clock, order_number, "succeed")

    @dev.post(
        "/{order_number}/fail",
        operation_id="devFailFakePayment",
        response_model=FakePaymentOut,
        responses=responses,
    )
    def fail(order_number: str, db: DB, user: User, provider: ProviderDep, clock: ClockDep) -> FakePaymentOut:
        """The card was declined (payment_intent.payment_failed with card_declined)."""
        return _simulate(db, user.id, provider, clock, order_number, "fail")

    @dev.post(
        "/{order_number}/setup-succeed",
        operation_id="devSucceedFakeSetup",
        response_model=FakePaymentOut,
        responses=responses,
    )
    def setup_succeed(order_number: str, db: DB, user: User, provider: ProviderDep, clock: ClockDep) -> FakePaymentOut:
        """A free trial's card was saved (setup_intent.succeeded with a test Visa card)."""
        return _simulate(db, user.id, provider, clock, order_number, "setup_succeed")

    return dev


router = build_router(get_settings())
