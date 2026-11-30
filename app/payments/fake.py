"""In-memory payment provider for dev and tests. Behaves like Stripe where it matters:

- The same idempotency key returns the same object instead of charging again.
- Payment method ids decide outcomes: "pm_card_visa" succeeds, "pm_card_declined" fails with
  card_declined, "pm_card_authentication_required" needs 3DS. A test card is matched by
  prefix, so per-account ids like "pm_card_declined_u7" (card ids are unique across accounts)
  behave like the card they are named after. As on Stripe, an off-session
  charge that needs 3DS is declined with authentication_required (ChargeResult
  requires_action, with the client_secret) and its intent is left in
  `requires_payment_method`, where the customer can still confirm it.
- `find_payment_intents` searches intents by metadata, like Stripe's search API.
- Intents remember their status: `get_payment_intent` reads it, `cancel_payment_intent` cancels
  one that isn't final, and `set_intent_status` lets a test (or the dev endpoints) play the
  customer completing 3D Secure or a bank settling a debit.
- Webhooks are signed like Stripe's (`t=<ts>,v1=<hmac>`), and `signed_event()` builds one,
  with the event's `created` Unix time like Stripe's, so out-of-order handling (C8) works in
  dev too.
"""

import hashlib
import hmac
import itertools
import json
import time
from dataclasses import dataclass, field, replace
from typing import Any

from app.payments.provider import (
    CardDetails,
    ChargeResult,
    IntentStatus,
    InvalidSignature,
    PaymentIntent,
    ProviderError,
    RefundResult,
    SetupIntent,
    WebhookEvent,
)


class _OwnerUnknownCard(CardDetails):
    """A card whose attachment the fake can't know (no SetupIntent was made): it carries no
    `customer_id` attribute at all, like a provider that doesn't report owners, so callers that
    check ownership with getattr(card, "customer_id", ...) treat it as unchecked rather than as
    attached to nobody."""

    def __getattribute__(self, name: str) -> Any:
        if name == "customer_id":
            raise AttributeError(name)
        return super().__getattribute__(name)

    def _key(self) -> tuple[str, str, str, int, int]:
        return (self.id, self.brand, self.last4, self.exp_month, self.exp_year)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _OwnerUnknownCard) and self._key() == other._key()

    def __hash__(self) -> int:
        return hash(self._key())

    def __repr__(self) -> str:
        return f"CardDetails(id={self.id!r}, brand={self.brand!r}, last4={self.last4!r}, owner unknown)"


CARDS = {
    "pm_card_visa": ("visa", "4242"),
    "pm_card_mastercard": ("mastercard", "4444"),
    "pm_card_declined": ("visa", "0002"),
    "pm_card_authentication_required": ("visa", "3155"),
}


def card_named_by(payment_method_id: str) -> str | None:
    """The test card a payment method id is named after: the id itself, or a per-account
    copy of it ("pm_card_declined_u7"). None for any other id (it behaves like pm_card_visa)."""
    for card in CARDS:
        if payment_method_id == card or payment_method_id.startswith(f"{card}_"):
            return card
    return None


@dataclass
class FakeProvider:
    webhook_secret: str = "whsec_fake_dev_secret"
    name: str = "fake"
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    _by_key: dict[tuple[str, str], Any] = field(default_factory=dict)
    _ids: "itertools.count[int]" = field(default_factory=lambda: itertools.count(1))
    _refunded: dict[str, int] = field(default_factory=dict)
    _amounts: dict[str, int] = field(default_factory=dict)
    _intents: dict[str, PaymentIntent] = field(default_factory=dict)
    _setup_intents: dict[str, str] = field(default_factory=dict)  # id -> status
    _setup_customers: dict[str, str] = field(default_factory=dict)  # id -> customer
    # Which customer a card is attached to (CardDetails.customer_id). A card not listed here is
    # attached to the customer of the newest SetupIntent (the browser confirms the SetupIntent
    # it was just given, as in the add-a-card flow). Before any SetupIntent the fake knows
    # nothing about attachments and reports no owner at all (see _OwnerUnknownCard).
    payment_method_customers: dict[str, str] = field(default_factory=dict)
    _last_setup_customer: str | None = None
    fail_next: ProviderError | None = None  # raise this on the next money-moving call

    def _id(self, prefix: str) -> str:
        return f"{prefix}_fake_{next(self._ids)}"

    def _once(self, op: str, key: str, make: Any) -> Any:
        if (op, key) not in self._by_key:
            if self.fail_next is not None:
                err, self.fail_next = self.fail_next, None
                raise err
            self._by_key[(op, key)] = make()
        return self._by_key[(op, key)]

    def count(self, op: str) -> int:
        """How many distinct objects an operation created (idempotent replays don't count)."""
        return sum(1 for (o, _k) in self._by_key if o == op)

    def create_customer(self, *, email: str, name: str, idempotency_key: str) -> str:
        self.calls.append(("create_customer", {"email": email}))
        return str(self._once("customer", idempotency_key, lambda: self._id("cus")))

    def create_payment_intent(
        self,
        *,
        amount_cents: int,
        currency: str,
        customer_id: str,
        idempotency_key: str,
        metadata: dict[str, str],
        save_payment_method: bool = False,
    ) -> PaymentIntent:
        self.calls.append(("create_payment_intent", {"amount_cents": amount_cents, "metadata": metadata}))

        def make() -> PaymentIntent:
            pid = self._id("pi")
            self._amounts[pid] = amount_cents
            intent = PaymentIntent(pid, f"{pid}_secret", "requires_payment_method", amount_cents, dict(metadata))
            self._intents[pid] = intent
            return intent

        result: PaymentIntent = self._once("payment_intent", idempotency_key, make)
        return result

    def charge_off_session(
        self,
        *,
        amount_cents: int,
        currency: str,
        customer_id: str,
        payment_method_id: str,
        idempotency_key: str,
        metadata: dict[str, str],
    ) -> ChargeResult:
        self.calls.append(("charge_off_session", {"amount_cents": amount_cents, "pm": payment_method_id}))

        def make() -> ChargeResult:
            pid = self._id("pi")
            self._amounts[pid] = amount_cents
            secret = f"{pid}_secret"
            meta = dict(metadata)
            card = card_named_by(payment_method_id)
            if card == "pm_card_declined":
                self._intents[pid] = PaymentIntent(pid, secret, "requires_payment_method", amount_cents, meta)
                return ChargeResult(pid, "failed", "card_declined", "Your card was declined.")
            if card == "pm_card_authentication_required":
                # Stripe's 402 authentication_required leaves the intent here, not in
                # requires_action; confirmCardPayment(client_secret) can still complete it.
                self._intents[pid] = PaymentIntent(pid, secret, "requires_payment_method", amount_cents, meta)
                return ChargeResult(
                    pid, "requires_action", "authentication_required", "3D Secure required.", client_secret=secret
                )
            self._intents[pid] = PaymentIntent(pid, secret, "succeeded", amount_cents, meta)
            return ChargeResult(pid, "succeeded")

        result: ChargeResult = self._once("charge", idempotency_key, make)
        return result

    def get_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        self.calls.append(("get_payment_intent", {"id": payment_intent_id}))
        intent = self._intents.get(payment_intent_id)
        if intent is None:
            raise ProviderError("resource_missing", f"No such payment_intent: {payment_intent_id}")
        return intent

    def find_payment_intents(self, *, metadata_key: str, metadata_value: str) -> list[PaymentIntent]:
        self.calls.append(("find_payment_intents", {metadata_key: metadata_value}))
        return [i for i in self._intents.values() if i.metadata.get(metadata_key) == metadata_value]

    def cancel_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        self.calls.append(("cancel_payment_intent", {"id": payment_intent_id}))
        intent = self.get_payment_intent(payment_intent_id)
        if intent.status in ("succeeded", "processing", "canceled"):
            raise ProviderError(
                "payment_intent_unexpected_state",
                f"This PaymentIntent's status is {intent.status}: it can't be canceled",
            )
        return self.set_intent_status(payment_intent_id, "canceled")

    def has_intent(self, payment_intent_id: str) -> bool:
        return payment_intent_id in self._intents

    def set_intent_status(self, payment_intent_id: str, status: IntentStatus) -> PaymentIntent:
        """Test/dev hook: what the provider would do on its own (3DS completed, debit settled)."""
        intent = replace(self._intents[payment_intent_id], status=status)
        self._intents[payment_intent_id] = intent
        return intent

    def refund(
        self,
        *,
        payment_id: str,
        amount_cents: int,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
    ) -> RefundResult:
        self.calls.append(
            (
                "refund",
                {
                    "payment_id": payment_id,
                    "amount_cents": amount_cents,
                    "idempotency_key": idempotency_key,
                    "metadata": metadata,
                },
            )
        )

        def make() -> RefundResult:
            paid = self._amounts.get(payment_id)
            already = self._refunded.get(payment_id, 0)
            if paid is not None and already + amount_cents > paid:
                raise ProviderError("amount_too_large", "Refund exceeds the remaining charge")
            self._refunded[payment_id] = already + amount_cents
            return RefundResult(self._id("re"), "succeeded")

        result: RefundResult = self._once("refund", idempotency_key, make)
        return result

    def create_setup_intent(
        self,
        *,
        customer_id: str,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
        payment_method_types: list[str] | None = None,
    ) -> SetupIntent:
        call: dict[str, Any] = {"customer_id": customer_id, "idempotency_key": idempotency_key, "metadata": metadata}
        if payment_method_types is not None:
            call["payment_method_types"] = payment_method_types
        self.calls.append(("create_setup_intent", call))

        def make() -> SetupIntent:
            sid = self._id("seti")
            self._setup_intents[sid] = "requires_payment_method"
            self._setup_customers[sid] = customer_id
            return SetupIntent(sid, f"{sid}_secret")

        self._last_setup_customer = customer_id

        result: SetupIntent = self._once("setup_intent", idempotency_key, make)
        return result

    def cancel_setup_intent(self, setup_intent_id: str) -> None:
        self.calls.append(("cancel_setup_intent", {"id": setup_intent_id}))
        status = self._setup_intents.get(setup_intent_id)
        if status is None:
            raise ProviderError("resource_missing", f"No such setup_intent: {setup_intent_id}")
        if status in ("succeeded", "canceled"):  # like Stripe: a final SetupIntent can't be canceled
            raise ProviderError("setup_intent_unexpected_state", f"This SetupIntent has a status of {status}")
        self._setup_intents[setup_intent_id] = "canceled"

    def get_setup_intent_status(self, setup_intent_id: str) -> str:
        self.calls.append(("get_setup_intent_status", {"id": setup_intent_id}))
        status = self._setup_intents.get(setup_intent_id)
        if status is None:
            raise ProviderError("resource_missing", f"No such setup_intent: {setup_intent_id}")
        return status

    def setup_intent_status(self, setup_intent_id: str) -> str | None:
        return self._setup_intents.get(setup_intent_id)

    def set_setup_intent_status(self, setup_intent_id: str, status: str) -> None:
        """Test/dev hook: the customer confirmed (or abandoned) the SetupIntent."""
        self._setup_intents[setup_intent_id] = status

    def confirm_setup_intent(self, setup_intent_id: str, payment_method_id: str) -> str | None:
        """Test/dev hook: the browser confirmed the SetupIntent with this card, which attaches the
        card to the SetupIntent's customer. Returns that customer."""
        self._setup_intents[setup_intent_id] = "succeeded"
        customer = self._setup_customers.get(setup_intent_id)
        if customer is not None:
            self.payment_method_customers[payment_method_id] = customer
        return customer

    def get_payment_method(self, payment_method_id: str) -> CardDetails:
        self.calls.append(("get_payment_method", {"pm": payment_method_id}))
        brand, last4 = CARDS[card_named_by(payment_method_id) or "pm_card_visa"]
        customer = self.payment_method_customers.get(payment_method_id, self._last_setup_customer)
        if customer is None:
            return _OwnerUnknownCard(payment_method_id, brand, last4, 12, 2030)
        return CardDetails(payment_method_id, brand, last4, 12, 2030, customer_id=customer)

    def detach_payment_method(self, payment_method_id: str) -> None:
        self.calls.append(("detach_payment_method", {"pm": payment_method_id}))

    # --- webhooks ---------------------------------------------------------------------

    def sign(self, payload: bytes, timestamp: int | None = None) -> str:
        ts = int(time.time()) if timestamp is None else timestamp
        mac = hmac.new(self.webhook_secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        return f"t={ts},v1={mac}"

    def signed_event(
        self,
        event_type: str,
        obj: dict[str, Any],
        event_id: str | None = None,
        *,
        created: int | None = None,
    ) -> tuple[bytes, str]:
        """A signed event like Stripe's. `created` (Unix seconds) defaults to now."""
        event = {
            "id": event_id or self._id("evt"),
            "type": event_type,
            "created": int(time.time()) if created is None else created,
            "data": {"object": obj},
        }
        body = json.dumps(event).encode()
        return body, self.sign(body)

    def parse_webhook(self, payload: bytes, signature: str | None) -> WebhookEvent:
        if not signature:
            raise InvalidSignature("missing signature")
        try:
            parts = dict(p.split("=", 1) for p in signature.split(","))
            ts = int(parts["t"])
        except (ValueError, KeyError) as exc:
            raise InvalidSignature("malformed signature") from exc
        if abs(time.time() - ts) > 300:
            raise InvalidSignature("timestamp outside tolerance")
        expected = hmac.new(self.webhook_secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, parts.get("v1", "")):
            raise InvalidSignature("signature mismatch")
        raw = json.loads(payload)
        return WebhookEvent(raw["id"], raw["type"], raw.get("data", {}).get("object", {}), raw)
