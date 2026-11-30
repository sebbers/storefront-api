"""The real payment provider: Stripe, through the official SDK (StripeClient, API v1).

Stripe only moves money; our database owns the billing state. Every mutating call passes an
idempotency key derived from our own rows ("order:<id>:pi", "customer:<user_id>", the refund
id), so a retried request returns the original object instead of charging again (C2, C7).

SDK errors never escape this module: card failures on off-session charges become a
ChargeResult (failed, or requires_action for 3D Secure), everything else a ProviderError.
"""

import json
import re
from typing import Any, Literal, cast

import stripe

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

_INTENT_STATUS: dict[str, IntentStatus] = {
    "requires_payment_method": "requires_payment_method",
    "requires_confirmation": "requires_payment_method",
    "requires_action": "requires_action",
    "processing": "processing",
    "requires_capture": "processing",
    "succeeded": "succeeded",
    "canceled": "canceled",
}


def metadata_for_key(idempotency_key: str) -> dict[str, str]:
    """Fallback metadata for a refund or SetupIntent whose caller passed none: our idempotency
    keys name our row ("refund:<id>", "order:<id>:seti"), so the object's webhooks can still be
    matched back to it even when they arrive before we stored the provider's id. Callers that
    pass `metadata` (checkout's SetupIntents) get exactly what they passed, plus the key."""
    meta = {"idempotency_key": idempotency_key}
    match = _KEY_PATTERN.match(idempotency_key)
    if match is not None:
        meta[f"{match['kind']}_id"] = match["id"]
    return meta


_KEY_PATTERN = re.compile(r"^(?P<kind>refund|order):(?P<id>\d+)(?::[a-z]+)?$")


def _metadata(metadata: dict[str, str] | None, idempotency_key: str) -> dict[str, str]:
    if metadata is None:
        return metadata_for_key(idempotency_key)
    return {**metadata, "idempotency_key": idempotency_key}


def _str_or_none(value: Any) -> str | None:
    return str(value) if value else None


def _intent(intent: Any) -> PaymentIntent:
    raw_meta = intent.to_dict().get("metadata")
    metadata = {str(k): str(v) for k, v in raw_meta.items()} if isinstance(raw_meta, dict) else {}
    return PaymentIntent(
        id=str(intent.id),
        client_secret=str(intent.client_secret),
        status=_INTENT_STATUS.get(str(intent.status), "requires_payment_method"),
        amount_cents=int(intent.amount),
        metadata=metadata,
    )


def _provider_error(exc: stripe.StripeError) -> ProviderError:
    """Stripe's error as ours. An InvalidRequestError (400/404: a detached card, a bad
    parameter) means Stripe refused the request and created nothing; an idempotency error
    (the key was used with other parameters) says nothing about whether money moved."""
    code = exc.code or type(exc).__name__
    invalid = isinstance(exc, stripe.InvalidRequestError) and not isinstance(exc, stripe.IdempotencyError)
    invalid = invalid and code != "idempotency_key_in_use"
    return ProviderError(
        str(code),
        exc.user_message or str(exc) or "Stripe request failed",
        kind="invalid_request" if invalid else "other",
    )


_SEARCH_TERM = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


class StripeProvider:
    name = "stripe"

    def __init__(self, secret_key: str, webhook_secret: str, *, client: stripe.StripeClient | None = None):
        if client is None and not secret_key:
            raise RuntimeError("STRIPE_SECRET_KEY is not set")
        self._client = client or stripe.StripeClient(secret_key, max_network_retries=2)
        self._webhook_secret = webhook_secret

    # --- customers and one-time payments ---------------------------------------------------

    def create_customer(self, *, email: str, name: str, idempotency_key: str) -> str:
        try:
            customer = self._client.v1.customers.create(
                params={"email": email, "name": name}, options={"idempotency_key": idempotency_key}
            )
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return str(customer.id)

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
        params: dict[str, Any] = {
            "amount": amount_cents,
            "currency": currency.lower(),
            "customer": customer_id,
            "metadata": metadata,
            "automatic_payment_methods": {"enabled": True},
        }
        if save_payment_method:
            params["setup_future_usage"] = "off_session"
        try:
            intent = self._client.v1.payment_intents.create(
                params=cast(Any, params), options={"idempotency_key": idempotency_key}
            )
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return _intent(intent)

    def get_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        try:
            intent = self._client.v1.payment_intents.retrieve(payment_intent_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return _intent(intent)

    def find_payment_intents(self, *, metadata_key: str, metadata_value: str) -> list[PaymentIntent]:
        """Stripe's search API (eventually consistent, about a minute behind writes: callers
        only search for attempts made long before)."""
        if not (_SEARCH_TERM.match(metadata_key) and _SEARCH_TERM.match(metadata_value)):
            raise ValueError("metadata search terms must be plain identifiers")
        found: list[PaymentIntent] = []
        params: dict[str, Any] = {"query": f"metadata['{metadata_key}']:'{metadata_value}'", "limit": 100}
        try:
            while True:
                page = self._client.v1.payment_intents.search(params=cast(Any, params))
                found.extend(_intent(i) for i in page.data)
                if not page.has_more or not page.next_page:
                    return found
                params = {**params, "page": page.next_page}
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

    def cancel_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        try:
            intent = self._client.v1.payment_intents.cancel(payment_intent_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return _intent(intent)

    # --- renewals: off-session charges --------------------------------------------------------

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
        params: dict[str, Any] = {
            "amount": amount_cents,
            "currency": currency.lower(),
            "customer": customer_id,
            "payment_method": payment_method_id,
            "off_session": True,
            "confirm": True,
            "metadata": metadata,
        }
        try:
            intent = self._client.v1.payment_intents.create(
                params=cast(Any, params), options={"idempotency_key": idempotency_key}
            )
        except stripe.CardError as exc:
            return self._card_failure(exc)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        status = str(intent.status)
        if status == "succeeded":
            return ChargeResult(str(intent.id), "succeeded")
        if status in ("processing", "requires_capture"):
            return ChargeResult(str(intent.id), "processing")
        if status == "requires_action":
            return ChargeResult(
                str(intent.id),
                "requires_action",
                "authentication_required",
                "Authentication needed",
                client_secret=_str_or_none(intent.client_secret),
            )
        error = intent.last_payment_error
        return ChargeResult(
            str(intent.id),
            "failed",
            str(getattr(error, "code", None) or "payment_failed"),
            str(getattr(error, "message", None) or "The payment failed"),
        )

    @staticmethod
    def _card_failure(exc: stripe.CardError) -> ChargeResult:
        """A declined off-session charge. Stripe answers 402 and includes the intent it created,
        so the failure is tied to an id we can store and retry later."""
        body = exc.json_body if isinstance(exc.json_body, dict) else {}
        error = body.get("error", {}) if isinstance(body, dict) else {}
        intent = error.get("payment_intent") or {}
        intent_id = str(intent.get("id") or error.get("payment_intent_id") or "")
        code = str(exc.code or error.get("code") or "card_declined")
        message = exc.user_message or str(error.get("message") or "Your card was declined.")
        if code == "authentication_required" or intent.get("status") == "requires_action":
            secret = intent.get("client_secret")
            return ChargeResult(
                intent_id,
                "requires_action",
                "authentication_required",
                message,
                client_secret=str(secret) if secret else None,
            )
        return ChargeResult(intent_id, "failed", str(error.get("decline_code") or code), message)

    # --- refunds, saved cards -----------------------------------------------------------------

    def refund(
        self,
        *,
        payment_id: str,
        amount_cents: int,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
    ) -> RefundResult:
        try:
            refund = self._client.v1.refunds.create(
                params={
                    "payment_intent": payment_id,
                    "amount": amount_cents,
                    "metadata": _metadata(metadata, idempotency_key),
                },
                options={"idempotency_key": idempotency_key},
            )
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        status = str(refund.status)
        mapped: Literal["pending", "succeeded", "failed"] = (
            "succeeded" if status == "succeeded" else "failed" if status in ("failed", "canceled") else "pending"
        )
        return RefundResult(str(refund.id), mapped)

    def create_setup_intent(
        self,
        *,
        customer_id: str,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
        payment_method_types: list[str] | None = None,
    ) -> SetupIntent:
        params: dict[str, Any] = {
            "customer": customer_id,
            "usage": "off_session",
            "metadata": _metadata(metadata, idempotency_key),
        }
        if payment_method_types is not None:
            params["payment_method_types"] = payment_method_types  # instead of automatic methods
        else:
            params["automatic_payment_methods"] = {"enabled": True}
        try:
            intent = self._client.v1.setup_intents.create(
                params=cast(Any, params), options={"idempotency_key": idempotency_key}
            )
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return SetupIntent(str(intent.id), str(intent.client_secret))

    def cancel_setup_intent(self, setup_intent_id: str) -> None:
        try:
            self._client.v1.setup_intents.cancel(setup_intent_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

    def get_setup_intent_status(self, setup_intent_id: str) -> str:
        try:
            intent = self._client.v1.setup_intents.retrieve(setup_intent_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        return str(intent.status)

    def get_payment_method(self, payment_method_id: str) -> CardDetails:
        try:
            pm = self._client.v1.payment_methods.retrieve(payment_method_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc
        card = pm.card
        if card is None:
            raise ProviderError("not_a_card", "Only cards are supported")
        customer = pm.to_dict().get("customer")
        customer_id = customer if isinstance(customer, str) else (customer or {}).get("id")
        return CardDetails(
            str(pm.id),
            str(card.brand),
            str(card.last4),
            int(card.exp_month),
            int(card.exp_year),
            customer_id=str(customer_id) if customer_id else None,
        )

    def detach_payment_method(self, payment_method_id: str) -> None:
        try:
            self._client.v1.payment_methods.detach(payment_method_id)
        except stripe.StripeError as exc:
            raise _provider_error(exc) from exc

    # --- webhooks -------------------------------------------------------------------------------

    def parse_webhook(self, payload: bytes, signature: str | None) -> WebhookEvent:
        """Verify the Stripe-Signature header against the raw body (tolerance 5 minutes)."""
        if not signature:
            raise InvalidSignature("missing signature")
        if not self._webhook_secret:
            raise InvalidSignature("STRIPE_WEBHOOK_SECRET is not set")
        try:
            stripe.Webhook.construct_event(payload, signature, self._webhook_secret)
        except stripe.SignatureVerificationError as exc:
            raise InvalidSignature(str(exc)) from exc
        except ValueError as exc:
            raise InvalidSignature("payload is not valid JSON") from exc
        raw = json.loads(payload)
        return WebhookEvent(str(raw["id"]), str(raw["type"]), raw.get("data", {}).get("object", {}), raw)
