"""In-memory payment provider for dev and tests. Behaves like Stripe where it matters:

- The same idempotency key returns the same object instead of charging again.
- Payment method ids decide outcomes: "pm_card_visa" succeeds, "pm_card_declined" fails with
  card_declined, "pm_card_authentication_required" needs 3DS (requires_action).
- Webhooks are signed like Stripe's (`t=<ts>,v1=<hmac>`), and `signed_event()` builds one,
  with the event's `created` Unix time like Stripe's, so out-of-order handling (C8) works in
  dev too.
"""

import hashlib
import hmac
import itertools
import json
import time
from dataclasses import dataclass, field
from typing import Any

from app.payments.provider import (
    CardDetails,
    ChargeResult,
    InvalidSignature,
    PaymentIntent,
    ProviderError,
    RefundResult,
    SetupIntent,
    WebhookEvent,
)

CARDS = {
    "pm_card_visa": ("visa", "4242"),
    "pm_card_mastercard": ("mastercard", "4444"),
    "pm_card_declined": ("visa", "0002"),
    "pm_card_authentication_required": ("visa", "3155"),
}


@dataclass
class FakeProvider:
    webhook_secret: str = "whsec_fake_dev_secret"
    name: str = "fake"
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    _by_key: dict[tuple[str, str], Any] = field(default_factory=dict)
    _ids: "itertools.count[int]" = field(default_factory=lambda: itertools.count(1))
    _refunded: dict[str, int] = field(default_factory=dict)
    _amounts: dict[str, int] = field(default_factory=dict)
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
            return PaymentIntent(pid, f"{pid}_secret", "requires_payment_method", amount_cents)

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
            if payment_method_id == "pm_card_declined":
                return ChargeResult(pid, "failed", "card_declined", "Your card was declined.")
            if payment_method_id == "pm_card_authentication_required":
                return ChargeResult(pid, "requires_action", "authentication_required", "3D Secure required.")
            return ChargeResult(pid, "succeeded")

        result: ChargeResult = self._once("charge", idempotency_key, make)
        return result

    def refund(self, *, payment_id: str, amount_cents: int, idempotency_key: str) -> RefundResult:
        self.calls.append(
            ("refund", {"payment_id": payment_id, "amount_cents": amount_cents, "idempotency_key": idempotency_key})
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

    def create_setup_intent(self, *, customer_id: str, idempotency_key: str) -> SetupIntent:
        self.calls.append(("create_setup_intent", {"customer_id": customer_id, "idempotency_key": idempotency_key}))

        def make() -> SetupIntent:
            sid = self._id("seti")
            return SetupIntent(sid, f"{sid}_secret")

        result: SetupIntent = self._once("setup_intent", idempotency_key, make)
        return result

    def get_payment_method(self, payment_method_id: str) -> CardDetails:
        self.calls.append(("get_payment_method", {"pm": payment_method_id}))
        brand, last4 = CARDS.get(payment_method_id, ("visa", "4242"))
        return CardDetails(payment_method_id, brand, last4, 12, 2030)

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
