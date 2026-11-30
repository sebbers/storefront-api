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


def test_off_session_intents_can_be_read_and_canceled() -> None:
    fake = FakeProvider()
    ok = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_visa",
        idempotency_key="a",
        metadata={"order_id": "1"},
    )
    assert fake.get_payment_intent(ok.id).status == "succeeded"
    assert fake.get_payment_intent(ok.id).metadata == {"order_id": "1"}
    with pytest.raises(ProviderError):
        fake.cancel_payment_intent(ok.id)  # money moved: can't be canceled

    action = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_authentication_required",
        idempotency_key="b",
        metadata={},
    )
    assert action.status == "requires_action" and action.client_secret == f"{action.id}_secret"
    assert fake.cancel_payment_intent(action.id).status == "canceled"
    assert fake.get_payment_intent(action.id).status == "canceled"

    with pytest.raises(ProviderError):
        fake.get_payment_intent("pi_unknown")


def test_set_intent_status_plays_the_customer_completing_3ds() -> None:
    fake = FakeProvider()
    action = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_authentication_required",
        idempotency_key="b",
        metadata={},
    )
    fake.set_intent_status(action.id, "succeeded")
    assert fake.get_payment_intent(action.id).status == "succeeded"


def test_setup_intent_cancel_and_payment_method_customer() -> None:
    fake = FakeProvider()
    setup = fake.create_setup_intent(customer_id="c", idempotency_key="s", metadata={"order_id": "3"})
    assert fake.calls[-1][1]["metadata"] == {"order_id": "3"}
    fake.cancel_setup_intent(setup.id)
    assert fake.setup_intent_status(setup.id) == "canceled"
    done = fake.create_setup_intent(customer_id="c", idempotency_key="t")
    fake.set_setup_intent_status(done.id, "succeeded")
    with pytest.raises(ProviderError):
        fake.cancel_setup_intent(done.id)

    unknown = FakeProvider().get_payment_method("pm_card_visa")  # no SetupIntent yet: owner unknown
    assert not hasattr(unknown, "customer_id") and unknown.last4 == "4242"
    assert unknown == FakeProvider().get_payment_method("pm_card_visa") and "owner unknown" in repr(unknown)
    assert fake.get_payment_method("pm_card_visa").customer_id == "c"  # the newest SetupIntent's
    fake.payment_method_customers["pm_card_visa"] = "cus_other"
    assert fake.get_payment_method("pm_card_visa").customer_id == "cus_other"


def test_lookup_intent_status_cancels_abandoned_and_treats_missing_as_canceled() -> None:
    from app.payments.provider import lookup_intent_status

    fake = FakeProvider()
    action = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_authentication_required",
        idempotency_key="x",
        metadata={},
    )
    assert lookup_intent_status(fake, action.id) == "canceled"
    assert fake.get_payment_intent(action.id).status == "canceled"
    assert lookup_intent_status(fake, "pi_gone") == "canceled"
    paid = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_visa",
        idempotency_key="y",
        metadata={},
    )
    assert lookup_intent_status(fake, paid.id) == "succeeded"


def test_off_session_3ds_decline_leaves_the_intent_like_stripe_does() -> None:
    """Stripe's 402 authentication_required leaves the intent in requires_payment_method, not
    requires_action; the customer can still confirm it with the client secret."""
    fake = FakeProvider()
    action = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_authentication_required",
        idempotency_key="z",
        metadata={"charge_attempt_id": "7", "order_id": "3"},
    )
    assert (action.status, action.client_secret) == ("requires_action", f"{action.id}_secret")
    assert fake.get_payment_intent(action.id).status == "requires_payment_method"


@pytest.mark.parametrize("left_in", ["requires_payment_method", "requires_action"])
def test_lookup_intent_cancels_every_open_intent_and_reports_what_it_found(left_in: str) -> None:
    from app.payments.provider import lookup_intent

    fake = FakeProvider()
    charge = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_authentication_required",
        idempotency_key="z",
        metadata={},
    )
    fake.set_intent_status(charge.id, left_in)  # type: ignore[arg-type]
    found = lookup_intent(fake, charge.id)
    assert (found.reported, found.status) == (left_in, "canceled")
    assert fake.get_payment_intent(charge.id).status == "canceled"


def test_lookup_intent_leaves_a_settling_intent_alone() -> None:
    from app.payments.provider import lookup_intent

    fake = FakeProvider()
    charge = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_visa",
        idempotency_key="p",
        metadata={},
    )
    fake.set_intent_status(charge.id, "processing")
    assert lookup_intent(fake, charge.id).status == "processing"
    assert not any(op == "cancel_payment_intent" for op, _ in fake.calls)


def test_find_attempt_intent_matches_the_attempt_and_its_order() -> None:
    from app.payments.provider import find_attempt_intent

    fake = FakeProvider()
    made = fake.charge_off_session(
        amount_cents=900,
        currency="USD",
        customer_id="c",
        payment_method_id="pm_card_visa",
        idempotency_key="k",
        metadata={"charge_attempt_id": "5", "order_id": "9"},
    )
    found = find_attempt_intent(fake, charge_attempt_id=5, order_id=9)
    assert found is not None and found.id == made.id
    assert find_attempt_intent(fake, charge_attempt_id=5, order_id=10) is None  # another database's order
    assert find_attempt_intent(fake, charge_attempt_id=6, order_id=9) is None


@pytest.mark.parametrize("suffix", ["", "_u1", "_u42"])
def test_test_cards_match_by_prefix_so_every_account_gets_the_demo_declines(suffix: str) -> None:
    """Card ids are unique across accounts, so each account's demo card carries a suffix
    ("pm_card_declined_u42"); it must still decline (or ask for 3DS) like the card it names."""
    fake = FakeProvider()
    common = {"amount_cents": 500, "currency": "usd", "customer_id": "c", "metadata": {}}
    declined = fake.charge_off_session(payment_method_id=f"pm_card_declined{suffix}", idempotency_key="a", **common)
    assert (declined.status, declined.failure_code) == ("failed", "card_declined")
    action = fake.charge_off_session(
        payment_method_id=f"pm_card_authentication_required{suffix}", idempotency_key="b", **common
    )
    assert (action.status, action.failure_code) == ("requires_action", "authentication_required")
    assert fake.charge_off_session(payment_method_id=f"pm_card_visa{suffix}", idempotency_key="c", **common).status == (
        "succeeded"
    )
    assert fake.get_payment_method(f"pm_card_declined{suffix}").last4 == "0002"
    assert fake.get_payment_method(f"pm_card_authentication_required{suffix}").last4 == "3155"
    assert fake.get_payment_method("pm_card_declinedx").last4 == "4242"  # not a copy of the test card
