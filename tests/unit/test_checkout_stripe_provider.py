"""StripeProvider against the real stripe SDK with its HTTP layer replaced (no network)."""

import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import stripe

from app.payments.provider import InvalidSignature, ProviderError
from app.payments.stripe_provider import StripeProvider, metadata_for_key

WHSEC = "whsec_test_secret"


class RecordingHTTP(stripe.HTTPClient):
    """Answers each (method, path) with a canned response and records what was sent."""

    name = "recording"

    def __init__(self) -> None:
        super().__init__()
        self.responses: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
        self.requests: list[dict[str, Any]] = []

    def respond(self, method: str, path: str, body: dict[str, Any], status: int = 200) -> None:
        self.responses[(method, path)] = (status, body)

    def request(
        self, method: str, url: str, headers: Any, post_data: Any = None, *, _usage: Any = None
    ) -> tuple[str, int, dict[str, str]]:
        path = urlparse(url).path
        raw = post_data.decode() if isinstance(post_data, bytes) else (post_data or "")
        params = {k: v[0] for k, v in parse_qs(raw).items()}
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        self.requests.append(
            {"method": method.upper(), "path": path, "headers": dict(headers or {}), "params": params, "query": query}
        )
        status, body = self.responses[(method.upper(), path)]
        return json.dumps(body), status, {"request-id": "req_test"}

    def close(self) -> None:
        pass

    @property
    def last(self) -> dict[str, Any]:
        return self.requests[-1]


@pytest.fixture
def http() -> RecordingHTTP:
    return RecordingHTTP()


@pytest.fixture
def provider(http: RecordingHTTP) -> StripeProvider:
    client = stripe.StripeClient("sk_test_123", http_client=http, max_network_retries=0)
    return StripeProvider("sk_test_123", WHSEC, client=client)


def intent(
    id: str = "pi_1", status: str = "requires_payment_method", amount: int = 4900, **extra: Any
) -> dict[str, Any]:
    return {
        "id": id,
        "object": "payment_intent",
        "status": status,
        "amount": amount,
        "client_secret": f"{id}_secret",
        **extra,
    }


def card_error(code: str, intent_status: str, decline_code: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {
        "type": "card_error",
        "code": code,
        "message": "Your card was declined." if code == "card_declined" else "Authentication required.",
        "payment_intent": intent("pi_off", intent_status),
    }
    if decline_code:
        error["decline_code"] = decline_code
    return {"error": error}


def test_requires_a_secret_key() -> None:
    with pytest.raises(RuntimeError):
        StripeProvider("", WHSEC)


def test_name() -> None:
    assert StripeProvider.name == "stripe"


def test_create_customer(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/customers", {"id": "cus_1", "object": "customer"})
    assert provider.create_customer(email="a@b.com", name="Ada", idempotency_key="customer:7") == "cus_1"
    assert http.last["params"] == {"email": "a@b.com", "name": "Ada"}
    assert http.last["headers"]["Idempotency-Key"] == "customer:7"
    assert http.last["headers"]["Authorization"] == "Bearer sk_test_123"


def test_create_payment_intent(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/payment_intents", intent())
    pi = provider.create_payment_intent(
        amount_cents=4900,
        currency="USD",
        customer_id="cus_1",
        idempotency_key="order:5:pi",
        metadata={"order_id": "5"},
    )
    assert (pi.id, pi.client_secret, pi.status, pi.amount_cents) == (
        "pi_1",
        "pi_1_secret",
        "requires_payment_method",
        4900,
    )
    params = http.last["params"]
    assert params["amount"] == "4900" and params["currency"] == "usd" and params["customer"] == "cus_1"
    assert params["metadata[order_id]"] == "5" and params["automatic_payment_methods[enabled]"] == "true"
    assert "setup_future_usage" not in params
    assert http.last["headers"]["Idempotency-Key"] == "order:5:pi"


def test_create_payment_intent_saving_the_card(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/payment_intents", intent(status="requires_confirmation"))
    pi = provider.create_payment_intent(
        amount_cents=900,
        currency="usd",
        customer_id="cus_1",
        idempotency_key="k",
        metadata={},
        save_payment_method=True,
    )
    assert http.last["params"]["setup_future_usage"] == "off_session"
    assert pi.status == "requires_payment_method"


def test_create_payment_intent_api_error_becomes_provider_error(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond(
        "POST",
        "/v1/payment_intents",
        {"error": {"type": "invalid_request_error", "code": "amount_too_small", "message": "Amount too small"}},
        status=400,
    )
    with pytest.raises(ProviderError) as exc:
        provider.create_payment_intent(
            amount_cents=1, currency="usd", customer_id="c", idempotency_key="k", metadata={}
        )
    assert exc.value.code == "amount_too_small"


def charge(provider: StripeProvider) -> Any:
    return provider.charge_off_session(
        amount_cents=900,
        currency="usd",
        customer_id="cus_1",
        payment_method_id="pm_1",
        idempotency_key="order:9:charge",
        metadata={"order_id": "9"},
    )


def test_off_session_charge_succeeds(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/payment_intents", intent("pi_off", "succeeded", 900))
    result = charge(provider)
    assert (result.id, result.status) == ("pi_off", "succeeded")
    params = http.last["params"]
    assert params["off_session"] == "true" and params["confirm"] == "true" and params["payment_method"] == "pm_1"
    assert http.last["headers"]["Idempotency-Key"] == "order:9:charge"


def test_off_session_card_declined(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond(
        "POST", "/v1/payment_intents", card_error("card_declined", "requires_payment_method", "insufficient_funds"), 402
    )
    result = charge(provider)
    assert (result.id, result.status, result.failure_code) == ("pi_off", "failed", "insufficient_funds")
    assert result.failure_message == "Your card was declined."


def test_off_session_authentication_required(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/payment_intents", card_error("authentication_required", "requires_action"), 402)
    result = charge(provider)
    assert (result.id, result.status, result.failure_code) == ("pi_off", "requires_action", "authentication_required")


def test_off_session_processing(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/payment_intents", intent("pi_off", "processing", 900))
    assert charge(provider).status == "processing"


@pytest.mark.parametrize(
    ("stripe_status", "ours"),
    [("succeeded", "succeeded"), ("pending", "pending"), ("failed", "failed"), ("canceled", "failed")],
)
def test_refund(provider: StripeProvider, http: RecordingHTTP, stripe_status: str, ours: str) -> None:
    http.respond("POST", "/v1/refunds", {"id": "re_1", "object": "refund", "status": stripe_status})
    result = provider.refund(payment_id="pi_1", amount_cents=500, idempotency_key="refund:3")
    assert (result.id, result.status) == ("re_1", ours)
    assert http.last["params"] == {
        "payment_intent": "pi_1",
        "amount": "500",
        "metadata[idempotency_key]": "refund:3",
        "metadata[refund_id]": "3",
    }
    assert http.last["headers"]["Idempotency-Key"] == "refund:3"


def test_setup_intent(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/setup_intents", {"id": "seti_1", "object": "setup_intent", "client_secret": "seti_1_s"})
    result = provider.create_setup_intent(customer_id="cus_1", idempotency_key="setup:1")
    assert (result.id, result.client_secret) == ("seti_1", "seti_1_s")
    assert http.last["params"]["usage"] == "off_session" and http.last["headers"]["Idempotency-Key"] == "setup:1"
    assert http.last["params"]["metadata[idempotency_key]"] == "setup:1"


def test_setup_intent_restricted_to_cards(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/setup_intents", {"id": "seti_5", "object": "setup_intent", "client_secret": "s"})
    provider.create_setup_intent(customer_id="cus_1", idempotency_key="setup:1:k", payment_method_types=["card"])
    params = http.last["params"]
    assert params["payment_method_types[0]"] == "card"
    assert not any(k.startswith("automatic_payment_methods") for k in params)  # Stripe refuses both


def test_setup_intent_without_types_uses_automatic_methods(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/setup_intents", {"id": "seti_6", "object": "setup_intent", "client_secret": "s"})
    provider.create_setup_intent(customer_id="cus_1", idempotency_key="order:9:seti")
    params = http.last["params"]
    assert params["automatic_payment_methods[enabled]"] == "true"
    assert not any(k.startswith("payment_method_types") for k in params)


def test_checkout_setup_intent_metadata_names_the_order(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/setup_intents", {"id": "seti_2", "object": "setup_intent", "client_secret": "seti_2_s"})
    provider.create_setup_intent(customer_id="cus_1", idempotency_key="order:42:seti")
    assert http.last["params"]["metadata[order_id]"] == "42"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("refund:7", {"idempotency_key": "refund:7", "refund_id": "7"}),
        ("order:12:seti", {"idempotency_key": "order:12:seti", "order_id": "12"}),
        ("customer:3", {"idempotency_key": "customer:3"}),
        ("refund:abc", {"idempotency_key": "refund:abc"}),
    ],
)
def test_metadata_for_key(key: str, expected: dict[str, str]) -> None:
    assert metadata_for_key(key) == expected


def test_payment_method_details_and_detach(provider: StripeProvider, http: RecordingHTTP) -> None:
    pm = {
        "id": "pm_1",
        "object": "payment_method",
        "card": {"brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030},
    }
    http.respond("GET", "/v1/payment_methods/pm_1", pm)
    details = provider.get_payment_method("pm_1")
    assert (details.brand, details.last4, details.exp_month, details.exp_year) == ("visa", "4242", 12, 2030)
    http.respond("POST", "/v1/payment_methods/pm_1/detach", {**pm, "customer": None})
    provider.detach_payment_method("pm_1")
    assert http.last["path"] == "/v1/payment_methods/pm_1/detach"


def sign(payload: bytes, secret: str = WHSEC, ts: int | None = None) -> str:
    ts = int(time.time()) if ts is None else ts
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


EVENT = json.dumps(
    {
        "id": "evt_1",
        "object": "event",
        "type": "payment_intent.succeeded",
        "data": {"object": intent(status="succeeded")},
    }
).encode()


def test_webhook_verified_on_raw_body(provider: StripeProvider) -> None:
    event = provider.parse_webhook(EVENT, sign(EVENT))
    assert (event.id, event.type, event.data["id"]) == ("evt_1", "payment_intent.succeeded", "pi_1")
    assert event.raw["data"]["object"]["status"] == "succeeded"


@pytest.mark.parametrize(
    "signature",
    [None, "", sign(EVENT, secret="whsec_other"), sign(EVENT, ts=int(time.time()) - 3600), "garbage"],
)
def test_webhook_bad_signatures(provider: StripeProvider, signature: str | None) -> None:
    with pytest.raises(InvalidSignature):
        provider.parse_webhook(EVENT, signature)


def test_webhook_tampered_body(provider: StripeProvider) -> None:
    with pytest.raises(InvalidSignature):
        provider.parse_webhook(EVENT.replace(b"pi_1", b"pi_2"), sign(EVENT))


def test_webhook_without_configured_secret(http: RecordingHTTP) -> None:
    p = StripeProvider("sk", "", client=stripe.StripeClient("sk", http_client=http))
    with pytest.raises(InvalidSignature):
        p.parse_webhook(EVENT, sign(EVENT))


# --- protocol additions: read and cancel intents, 3DS client secrets, metadata, customers ------


def test_get_payment_intent(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("GET", "/v1/payment_intents/pi_9", intent("pi_9", "requires_action", 700, metadata={"order_id": "4"}))
    got = provider.get_payment_intent("pi_9")
    assert (got.id, got.status, got.amount_cents, got.client_secret) == ("pi_9", "requires_action", 700, "pi_9_secret")
    assert got.metadata == {"order_id": "4"}


def test_get_payment_intent_missing_becomes_provider_error(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond(
        "GET",
        "/v1/payment_intents/pi_x",
        {"error": {"type": "invalid_request_error", "code": "resource_missing", "message": "No such intent"}},
        404,
    )
    with pytest.raises(ProviderError) as exc:
        provider.get_payment_intent("pi_x")
    assert exc.value.code == "resource_missing"


def test_cancel_payment_intent(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/payment_intents/pi_9/cancel", intent("pi_9", "canceled"))
    assert provider.cancel_payment_intent("pi_9").status == "canceled"
    assert http.last["path"] == "/v1/payment_intents/pi_9/cancel"


def test_off_session_requires_action_keeps_the_client_secret(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/payment_intents", card_error("authentication_required", "requires_action"), 402)
    result = provider.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="cus_1",
        payment_method_id="pm_1",
        idempotency_key="k",
        metadata={},
    )
    assert result.status == "requires_action" and result.client_secret == "pi_off_secret"


def test_off_session_requires_action_without_error_keeps_the_client_secret(
    provider: StripeProvider, http: RecordingHTTP
) -> None:
    http.respond("POST", "/v1/payment_intents", intent("pi_3ds", "requires_action", 900))
    result = provider.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="cus_1",
        payment_method_id="pm_1",
        idempotency_key="k",
        metadata={},
    )
    assert (result.status, result.client_secret) == ("requires_action", "pi_3ds_secret")


def test_refund_with_explicit_metadata(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/refunds", {"id": "re_2", "object": "refund", "status": "succeeded"})
    provider.refund(payment_id="pi_1", amount_cents=100, idempotency_key="refund:8", metadata={"refund_id": "8"})
    params = http.last["params"]
    assert params["metadata[refund_id]"] == "8" and params["metadata[idempotency_key]"] == "refund:8"


def test_setup_intent_with_explicit_metadata_and_cancel(provider: StripeProvider, http: RecordingHTTP) -> None:
    http.respond("POST", "/v1/setup_intents", {"id": "seti_3", "object": "setup_intent", "client_secret": "s"})
    provider.create_setup_intent(customer_id="cus_1", idempotency_key="order:5:seti", metadata={"order_id": "5"})
    assert http.last["params"]["metadata[order_id]"] == "5"
    http.respond("POST", "/v1/setup_intents/seti_3/cancel", {"id": "seti_3", "object": "setup_intent"})
    provider.cancel_setup_intent("seti_3")
    assert http.last["path"] == "/v1/setup_intents/seti_3/cancel"


def test_cancel_of_an_already_canceled_setup_intent_and_its_status(
    provider: StripeProvider, http: RecordingHTTP
) -> None:
    """Stripe refuses to cancel a canceled SetupIntent with setup_intent_unexpected_state, the
    same code as for a succeeded one; its status tells the two apart."""
    error = {
        "error": {
            "type": "invalid_request_error",
            "code": "setup_intent_unexpected_state",
            "message": "You cannot cancel this SetupIntent because it has a status of canceled.",
        }
    }
    http.respond("POST", "/v1/setup_intents/seti_4/cancel", error, status=400)
    with pytest.raises(ProviderError) as refused:
        provider.cancel_setup_intent("seti_4")
    assert refused.value.code == "setup_intent_unexpected_state"
    http.respond("GET", "/v1/setup_intents/seti_4", {"id": "seti_4", "object": "setup_intent", "status": "canceled"})
    assert provider.get_setup_intent_status("seti_4") == "canceled"


def test_payment_method_customer(provider: StripeProvider, http: RecordingHTTP) -> None:
    card = {"brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030}
    http.respond(
        "GET", "/v1/payment_methods/pm_2", {"id": "pm_2", "object": "payment_method", "card": card, "customer": "cus_7"}
    )
    assert provider.get_payment_method("pm_2").customer_id == "cus_7"
    http.respond(
        "GET", "/v1/payment_methods/pm_3", {"id": "pm_3", "object": "payment_method", "card": card, "customer": None}
    )
    assert provider.get_payment_method("pm_3").customer_id is None


def test_find_payment_intents_searches_metadata_and_follows_pages(
    provider: StripeProvider, http: RecordingHTTP
) -> None:
    pages = iter(
        [
            {
                "object": "search_result",
                "data": [intent("pi_a", "canceled", 700, metadata={"charge_attempt_id": "12", "order_id": "4"})],
                "has_more": True,
                "next_page": "page_2",
                "url": "/v1/payment_intents/search",
            },
            {
                "object": "search_result",
                "data": [intent("pi_b", "succeeded", 700, metadata={"charge_attempt_id": "12", "order_id": "4"})],
                "has_more": False,
                "next_page": None,
                "url": "/v1/payment_intents/search",
            },
        ]
    )
    original = http.request

    def paged(method: str, url: str, headers: Any, post_data: Any = None, **kw: Any) -> tuple[str, int, dict[str, str]]:
        http.respond("GET", "/v1/payment_intents/search", next(pages))
        return original(method, url, headers, post_data, **kw)

    http.request = paged  # type: ignore[method-assign]
    found = provider.find_payment_intents(metadata_key="charge_attempt_id", metadata_value="12")
    assert [(i.id, i.status) for i in found] == [("pi_a", "canceled"), ("pi_b", "succeeded")]
    first, second = http.requests
    assert first["query"]["query"] == "metadata['charge_attempt_id']:'12'"
    assert second["query"]["page"] == "page_2"


def test_find_payment_intents_refuses_anything_but_plain_terms(provider: StripeProvider) -> None:
    with pytest.raises(ValueError):
        provider.find_payment_intents(metadata_key="charge_attempt_id", metadata_value="1' OR status:'succeeded")


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (
            400,
            {"error": {"type": "invalid_request_error", "code": "resource_missing", "message": "No such pm"}},
            "invalid_request",
        ),
        (
            400,
            {"error": {"type": "idempotency_error", "message": "Keys can only be used with the same parameters"}},
            "other",
        ),
        (500, {"error": {"type": "api_error", "message": "Something went wrong"}}, "other"),
    ],
)
def test_provider_errors_say_whether_the_request_was_refused(
    provider: StripeProvider, http: RecordingHTTP, status: int, body: dict[str, Any], kind: str
) -> None:
    """Only a refused request (invalid_request) proves nothing was created: an idempotency
    error or an outage says nothing about whether money moved."""
    http.respond("POST", "/v1/payment_intents", body, status)
    with pytest.raises(ProviderError) as exc:
        provider.charge_off_session(
            amount_cents=900,
            currency="USD",
            customer_id="cus_1",
            payment_method_id="pm_1",
            idempotency_key="order:1:attempt:1",
            metadata={},
        )
    assert exc.value.kind == kind
