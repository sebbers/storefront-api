"""The payment provider boundary. Stripe (and later PayPal) only move money; billing state
lives in our database. Every call that moves money takes an idempotency key derived from our
own row id (order, refund, renewal order), so a retried call can never charge twice (C2, C7).
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol


def charge_attempt_key(order_id: int, attempt_id: int) -> str:
    """The idempotency key of an off-session charge (renewal or usage invoice): one per
    charge_attempts row, which is committed before the call and stores the card and amount.
    Replaying an unrecorded attempt sends exactly the same request again, so it can neither
    charge twice nor trip the provider's "same key, different parameters" error after the
    customer switched cards."""
    return f"order:{order_id}:attempt:{attempt_id}"


def charge_metadata(order_id: int, order_number: str, attempt_id: int, **extra: int) -> dict[str, str]:
    """What an off-session charge carries, so its webhooks can be matched to the order (and
    the attempt) even when they arrive before we recorded the intent's id."""
    return {
        "order_id": str(order_id),
        "order_number": order_number,
        "charge_attempt_id": str(attempt_id),
        **{k: str(v) for k, v in extra.items()},
    }


class InvalidSignature(Exception):
    pass


class ProviderError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


IntentStatus = Literal["requires_payment_method", "requires_action", "processing", "succeeded", "canceled"]


@dataclass(frozen=True)
class PaymentIntent:
    id: str
    client_secret: str
    status: IntentStatus
    amount_cents: int
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ChargeResult:
    id: str
    status: Literal["succeeded", "failed", "requires_action", "processing"]
    failure_code: str | None = None
    failure_message: str | None = None
    # Set when status is requires_action: the frontend confirms the intent with it
    # (stripe.confirmCardPayment) and the payment_intent.succeeded webhook completes it.
    client_secret: str | None = None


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
    # The provider customer the card is attached to (None: not attached to any). A card can
    # only be charged off-session for the customer it is attached to.
    customer_id: str | None = None


@dataclass(frozen=True)
class WebhookEvent:
    id: str
    type: str
    data: dict[str, Any] = field(default_factory=dict)  # the event's data.object
    raw: dict[str, Any] = field(default_factory=dict)


def lookup_intent_status(provider: "PaymentProvider", payment_intent_id: str) -> IntentStatus:
    """Where an earlier attempt's intent stands, canceling it first if it still waits for the
    customer (an abandoned 3D Secure step), so it can't be paid on top of a new attempt. An
    intent the provider doesn't know (resource_missing: e.g. the in-memory FakeProvider after
    a dev restart) never collected anything and counts as canceled. Other provider errors
    propagate: the caller's job retries."""
    try:
        status = provider.get_payment_intent(payment_intent_id).status
    except ProviderError as exc:
        if exc.code == "resource_missing":
            return "canceled"
        raise
    if status != "requires_action":
        return status
    try:
        return provider.cancel_payment_intent(payment_intent_id).status
    except ProviderError:
        return provider.get_payment_intent(payment_intent_id).status  # it moved meanwhile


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

    def get_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        """The intent's current status, straight from the provider (not from webhooks)."""
        ...

    def cancel_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        """Cancel an intent nobody will complete (an abandoned 3D Secure step), so it can't be
        paid later on top of a newer attempt. ProviderError if it can't be canceled any more
        (it succeeded meanwhile): the caller re-reads it."""
        ...

    def refund(
        self,
        *,
        payment_id: str,
        amount_cents: int,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
    ) -> RefundResult: ...

    def create_setup_intent(
        self, *, customer_id: str, idempotency_key: str, metadata: dict[str, str] | None = None
    ) -> SetupIntent: ...

    def cancel_setup_intent(self, setup_intent_id: str) -> None:
        """Cancel a SetupIntent that will never be confirmed (an abandoned free-trial checkout)."""
        ...

    def get_payment_method(self, payment_method_id: str) -> CardDetails: ...

    def detach_payment_method(self, payment_method_id: str) -> None: ...

    def parse_webhook(self, payload: bytes, signature: str | None) -> WebhookEvent:
        """Verify the signature against the raw body; raise InvalidSignature if it's wrong."""
        ...
