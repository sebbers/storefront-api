"""POST /webhooks/stripe: verify, store, enqueue, 200. Processing happens in the worker."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel

from app.deps import DB
from app.errors import AppError
from app.payments import ProviderDep
from app.payments.provider import InvalidSignature
from app.schemas.common import ErrorResponse
from app.services import webhooks as webhook_service

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class WebhookAck(BaseModel):
    received: bool
    duplicate: bool


async def raw_body(request: Request) -> bytes:
    """The exact bytes Stripe signed: the signature is over the raw body, not parsed JSON."""
    return await request.body()


@router.post(
    "/stripe",
    operation_id="receiveStripeWebhook",
    response_model=WebhookAck,
    responses={400: {"model": ErrorResponse}},
)
def stripe_webhook(
    db: DB,
    provider: ProviderDep,
    body: Annotated[bytes, Depends(raw_body)],
    stripe_signature: Annotated[str | None, Header(alias="Stripe-Signature")] = None,
) -> WebhookAck:
    try:
        event = provider.parse_webhook(body, stripe_signature)
    except InvalidSignature as exc:
        raise AppError("invalid_signature", "Webhook signature verification failed") from exc
    created = webhook_service.receive(db, provider="stripe", event=event)
    return WebhookAck(received=True, duplicate=not created)
