"""FakeProvider behaves like Stripe where our code depends on it."""

import json
import time

import pytest

from app.payments.fake import FakeProvider
from app.payments.provider import InvalidSignature, ProviderError


def test_signed_event_carries_created_like_stripe() -> None:
    fake = FakeProvider()
    before = int(time.time())
    body, signature = fake.signed_event("payment_intent.succeeded", {"id": "pi_1"}, event_id="evt_1")
    raw = json.loads(body)
    assert raw["id"] == "evt_1" and raw["type"] == "payment_intent.succeeded"
    assert isinstance(raw["created"], int) and before <= raw["created"] <= int(time.time())
    event = fake.parse_webhook(body, signature)
    assert event.raw["created"] == raw["created"] and event.data == {"id": "pi_1"}


def test_signed_event_with_explicit_created() -> None:
    fake = FakeProvider()
    body, _ = fake.signed_event("payment_intent.processing", {"id": "pi_1"}, created=1_700_000_000)
    assert json.loads(body)["created"] == 1_700_000_000


def test_wrong_secret_is_rejected() -> None:
    body, signature = FakeProvider(webhook_secret="a").signed_event("ping", {})
    with pytest.raises(InvalidSignature):
        FakeProvider(webhook_secret="b").parse_webhook(body, signature)


def test_refund_is_idempotent_and_never_exceeds_the_charge() -> None:
    fake = FakeProvider()
    intent = fake.create_payment_intent(
        amount_cents=1000, currency="USD", customer_id="cus", idempotency_key="order:1:pi", metadata={}
    )
    first = fake.refund(payment_id=intent.id, amount_cents=600, idempotency_key="refund:1")
    assert fake.refund(payment_id=intent.id, amount_cents=600, idempotency_key="refund:1") == first
    assert fake.count("refund") == 1
    with pytest.raises(ProviderError) as exc:
        fake.refund(payment_id=intent.id, amount_cents=500, idempotency_key="refund:2")
    assert exc.value.code == "amount_too_large"


def test_setup_intent_is_idempotent() -> None:
    fake = FakeProvider()
    a = fake.create_setup_intent(customer_id="cus", idempotency_key="order:1:seti")
    assert fake.create_setup_intent(customer_id="cus", idempotency_key="order:1:seti") == a
    assert a.client_secret == f"{a.id}_secret" and fake.count("setup_intent") == 1
