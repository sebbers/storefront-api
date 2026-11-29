"""The payment provider boundary. Stripe (and later PayPal) only move money; billing state
lives in our database. Every call that moves money takes an idempotency key derived from our
own row id (order, refund, renewal order), so a retried call can never charge twice (C2, C7).
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol


class InvalidSignature(Exception):
    pass


class ProviderError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PaymentIntent:
    id: str
    client_secret: str
    status: Literal["requires_payment_method", "requires_action", "processing", "succeeded", "canceled"]
    amount_cents: int


@dataclass(frozen=True)
class ChargeResult:
    id: str
    status: Literal["succeeded", "failed", "requires_action", "processing"]
    failure_code: str | None = None
    failure_message: str | None = None


@dataclass(frozen=True)
class RefundResult:
    id: str
    status: Literal["pending", "succeeded", "failed"]


@dataclass(frozen=True)
class SetupIntent:
    id: str
    client_secret: str


@dataclass(frozen=True)
class CardDetails:
    id: str
    brand: str
    last4: str
    exp_month: int
    exp_year: int


@dataclass(frozen=True)
class WebhookEvent:
    id: str
    type: str
    data: dict[str, Any] = field(default_factory=dict)  # the event's data.object
    raw: dict[str, Any] = field(default_factory=dict)


class PaymentProvider(Protocol):
    name: str

    def create_customer(self, *, email: str, name: str, idempotency_key: str) -> str: ...

    def create_payment_intent(
        self,
        *,
        amount_cents: int,
        currency: str,
        customer_id: str,
        idempotency_key: str,
        metadata: dict[str, str],
        save_payment_method: bool = False,
    ) -> PaymentIntent: ...

    def charge_off_session(
        self,
        *,
        amount_cents: int,
        currency: str,
        customer_id: str,
        payment_method_id: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> ChargeResult: ...

    def refund(self, *, payment_id: str, amount_cents: int, idempotency_key: str) -> RefundResult: ...

    def create_setup_intent(self, *, customer_id: str, idempotency_key: str) -> SetupIntent: ...

    def get_payment_method(self, payment_method_id: str) -> CardDetails: ...

    def detach_payment_method(self, payment_method_id: str) -> None: ...

    def parse_webhook(self, payload: bytes, signature: str | None) -> WebhookEvent:
        """Verify the signature against the raw body; raise InvalidSignature if it's wrong."""
        ...
