"""Free-trial checkouts (mode "setup"): the SetupIntent carries the order in its metadata and is
remembered on the order; an abandoned one is canceled at the provider when its order expires;
and a trial never starts on a card that can't be charged later (payment_method.not_reusable)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.handlers import payments as payment_handlers
from app.jobs.registry import get_handler
from app.payments.fake import FakeProvider
from app.payments.provider import ProviderError
from app.services import checkout as checkout_service
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_to_cart,
    checkout,
    make_fake,
    order_row,
    provider_override,
    run_jobs,
    send_webhook,
)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    f = make_fake()
    monkeypatch.setattr(payment_handlers, "get_provider", lambda: f)
    return f


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


@pytest.fixture
def buyer(shop: TestClient, db: Session) -> int:
    user = make_user(db, email="trial@example.com", name="Tess Trial")
    login(shop, db, user)
    return user


def trial_checkout(shop: TestClient, db: Session) -> Any:
    _, price = make_product(db, name="Pro plan", amount_cents=1500, kind="recurring", interval="month", trial_days=14)
    add_to_cart(shop, price)
    return order_row(db, checkout(shop)["order_number"])


def setup_succeeded(db: Session, order: Any, setup_id: str, pm: str) -> dict[str, Any]:
    customer = db.execute(text("SELECT stripe_customer_id FROM users WHERE id = :u"), {"u": order.user_id}).scalar()
    return {
        "id": setup_id,
        "object": "setup_intent",
        "status": "succeeded",
        "payment_method": pm,
        "customer": customer,
        "metadata": {"order_id": str(order.id)},
    }


def deliver(shop: TestClient, db: Session, fake: FakeProvider, obj: dict[str, Any]) -> None:
    assert send_webhook(shop, fake, "setup_intent.succeeded", obj).status_code == 200
    run_jobs(db, kinds={"process_webhook"})


def test_setup_intent_metadata_names_the_order_and_the_order_remembers_it(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    order = trial_checkout(shop, db)
    (_, call) = next(c for c in fake.calls if c[0] == "create_setup_intent")
    assert call["metadata"] == {"order_id": str(order.id), "order_number": order.number}
    assert order.setup_intent_id is not None and order.setup_intent_id.startswith("seti_fake_")


def test_expiring_an_abandoned_trial_cancels_its_setup_intent(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    order = trial_checkout(shop, db)
    db.execute(text("UPDATE orders SET created_at = now() - interval '25 hours' WHERE id = :id"), {"id": order.id})
    handler = get_handler("checkout_expire_setups")
    assert handler is not None
    handler(db, {}, FrozenClock(datetime.now(UTC)))
    assert order_row(db, order.number).status == "canceled"
    assert fake.setup_intent_status(order.setup_intent_id) == "canceled"
    assert ("cancel_setup_intent", {"id": order.setup_intent_id}) in fake.calls


def test_a_setup_confirmed_just_before_expiry_is_left_for_its_webhook_which_starts_the_trial(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    """The customer confirmed the SetupIntent (its webhook delayed): the provider refuses to
    cancel it, so the expiry leaves the order pending, and the late webhook pays it."""
    order = trial_checkout(shop, db)
    fake.confirm_setup_intent(order.setup_intent_id, "pm_card_visa")
    db.execute(text("UPDATE orders SET created_at = now() - interval '25 hours' WHERE id = :id"), {"id": order.id})
    assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC), provider=fake) == 0
    assert order_row(db, order.number).status == "pending"
    deliver(shop, db, fake, setup_succeeded(db, order, order.setup_intent_id, "pm_card_visa"))
    assert order_row(db, order.number).status == "paid"
    flagged = db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'order.needs_review'")).scalar_one()
    assert flagged == 0


def test_a_confirmation_racing_the_expiry_is_never_lost(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SetupIntent is canceled at the provider before the order: a customer confirming at
    that moment either wins at the provider (the order stays pending for the webhook) or loses
    (the SetupIntent is canceled, so no card was saved and the order is canceled)."""
    order = trial_checkout(shop, db)
    db.execute(text("UPDATE orders SET created_at = now() - interval '25 hours' WHERE id = :id"), {"id": order.id})
    db.commit()
    real_cancel = fake.cancel_setup_intent

    def confirm_then_cancel(setup_intent_id: str) -> None:
        fake.confirm_setup_intent(setup_intent_id, "pm_card_visa")  # the customer is just faster
        real_cancel(setup_intent_id)

    monkeypatch.setattr(fake, "cancel_setup_intent", confirm_then_cancel)
    assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC), provider=fake) == 0
    assert order_row(db, order.number).status == "pending"


def test_an_unreachable_provider_leaves_the_order_for_the_next_run(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = trial_checkout(shop, db)
    db.execute(text("UPDATE orders SET created_at = now() - interval '25 hours' WHERE id = :id"), {"id": order.id})
    db.commit()

    def down(setup_intent_id: str) -> None:
        raise ProviderError("api_connection_error", "Stripe is unreachable")

    with monkeypatch.context() as m:
        m.setattr(fake, "cancel_setup_intent", down)
        assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC), provider=fake) == 0
    assert order_row(db, order.number).status == "pending"
    assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC), provider=fake) == 1
    assert order_row(db, order.number).status == "canceled"
    assert fake.setup_intent_status(order.setup_intent_id) == "canceled"


def test_a_setup_intent_the_provider_no_longer_knows_still_expires_the_order(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    order = trial_checkout(shop, db)
    db.execute(
        text(
            "UPDATE orders SET created_at = now() - interval '25 hours', setup_intent_id = 'seti_gone' WHERE id = :id"
        ),
        {"id": order.id},
    )
    assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC), provider=fake) == 1
    assert order_row(db, order.number).status == "canceled"


def test_expiry_without_a_provider_or_a_remembered_intent_still_cancels(db: Session, buyer: int) -> None:
    order_id = db.execute(
        text(
            "INSERT INTO orders (user_id, kind, subtotal_cents, total_cents, created_at)"
            " VALUES (:u, 'checkout', 0, 0, now() - interval '2 days') RETURNING id"
        ),
        {"u": buyer},
    ).scalar_one()
    assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC)) == 1
    status = db.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one()
    assert status == "canceled"


def test_trial_does_not_start_on_a_card_attached_to_another_customer(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    order = trial_checkout(shop, db)
    fake.payment_method_customers["pm_card_visa"] = "cus_somebody_else"
    deliver(shop, db, fake, setup_succeeded(db, order, order.setup_intent_id, "pm_card_visa"))

    after = order_row(db, order.number)
    assert (after.status, after.paid_at) == ("failed", None)
    assert db.execute(text("SELECT count(*) FROM subscriptions WHERE user_id = :u"), {"u": buyer}).scalar_one() == 0
    assert db.execute(text("SELECT count(*) FROM payment_methods WHERE user_id = :u"), {"u": buyer}).scalar_one() == 0
    reason = db.execute(text("SELECT after->>'reason' FROM audit_log WHERE action = 'order.setup_failed'")).scalar()
    assert reason == "payment_method.not_reusable"
    note = db.execute(text("SELECT last_error FROM webhook_events ORDER BY id DESC LIMIT 1")).scalar()
    assert note == "setup_failed: payment_method.not_reusable"


def test_trial_does_not_start_on_a_card_saved_for_another_account(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    other = make_user(db, email="other@example.com")
    db.execute(
        text(
            "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4)"
            " VALUES (:u, 'fake', 'pm_card_visa', 'visa', '4242')"
        ),
        {"u": other},
    )
    order = trial_checkout(shop, db)
    fake.confirm_setup_intent(order.setup_intent_id, "pm_card_visa")
    deliver(shop, db, fake, setup_succeeded(db, order, order.setup_intent_id, "pm_card_visa"))
    assert order_row(db, order.number).status == "failed"
    assert db.execute(text("SELECT count(*) FROM subscriptions WHERE user_id = :u"), {"u": buyer}).scalar_one() == 0


def test_trial_starts_on_the_customers_own_card(shop: TestClient, db: Session, buyer: int, fake: FakeProvider) -> None:
    order = trial_checkout(shop, db)
    fake.confirm_setup_intent(order.setup_intent_id, "pm_card_visa")
    deliver(shop, db, fake, setup_succeeded(db, order, order.setup_intent_id, "pm_card_visa"))
    assert order_row(db, order.number).status == "paid"
    sub = db.execute(text("SELECT status, payment_method_id FROM subscriptions WHERE user_id = :u"), {"u": buyer}).one()
    assert sub.status == "trialing" and sub.payment_method_id is not None


def test_a_removed_card_of_the_same_customer_is_brought_back_for_the_trial(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    db.execute(
        text(
            "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4, detached_at)"
            " VALUES (:u, 'fake', 'pm_card_visa', 'visa', '0000', now())"
        ),
        {"u": buyer},
    )
    order = trial_checkout(shop, db)
    fake.confirm_setup_intent(order.setup_intent_id, "pm_card_visa")
    deliver(shop, db, fake, setup_succeeded(db, order, order.setup_intent_id, "pm_card_visa"))
    assert order_row(db, order.number).status == "paid"
    card = db.execute(
        text("SELECT detached_at, is_default, last4 FROM payment_methods WHERE user_id = :u"), {"u": buyer}
    ).one()
    assert (card.detached_at, card.is_default, card.last4.strip()) == (None, True, "4242")


def stale_trial_order(db: Session, user_id: int, setup_intent_id: str | None) -> int:
    order_id: int = db.execute(
        text(
            "INSERT INTO orders (user_id, kind, subtotal_cents, total_cents, created_at, setup_intent_id)"
            " VALUES (:u, 'checkout', 0, 0, now() - interval '2 days', :sid) RETURNING id"
        ),
        {"u": user_id, "sid": setup_intent_id},
    ).scalar_one()
    return order_id


def order_status(db: Session, order_id: int) -> str:
    return str(db.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one())


def test_a_setup_intent_already_canceled_at_the_provider_still_expires_the_order(
    db: Session, buyer: int, fake: FakeProvider
) -> None:
    """Stripe answers setup_intent_unexpected_state for an already-canceled SetupIntent too (an
    earlier run canceled it, then died before the order): that is done, not "confirmed"."""
    setup = fake.create_setup_intent(customer_id="cus_x", idempotency_key="old")
    fake.cancel_setup_intent(setup.id)
    with pytest.raises(ProviderError) as refused:
        fake.cancel_setup_intent(setup.id)
    assert refused.value.code == "setup_intent_unexpected_state"
    order_id = stale_trial_order(db, buyer, setup.id)
    assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC), provider=fake) == 1
    assert order_status(db, order_id) == "canceled"


def test_orders_left_pending_do_not_starve_newer_abandoned_ones(
    db: Session, buyer: int, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full batch of confirmed-but-unpaid orders (webhook still on its way) must not keep the
    expiry from ever reaching the abandoned orders behind them."""
    monkeypatch.setattr(checkout_service, "EXPIRE_BATCH", 3)
    confirmed = []
    for i in range(7):
        setup = fake.create_setup_intent(customer_id="cus_x", idempotency_key=f"done-{i}")
        fake.set_setup_intent_status(setup.id, "succeeded")
        confirmed.append(stale_trial_order(db, buyer, setup.id))
    abandoned = fake.create_setup_intent(customer_id="cus_x", idempotency_key="abandoned")
    newest = stale_trial_order(db, buyer, abandoned.id)
    assert checkout_service.expire_abandoned_setups(db, now=datetime.now(UTC), provider=fake) == 1
    assert order_status(db, newest) == "canceled"
    assert all(order_status(db, o) == "pending" for o in confirmed)


def review_flags(db: Session, order_id: int) -> list[Any]:
    return list(
        db.execute(
            text(
                "SELECT after FROM audit_log WHERE action = 'order.needs_review'"
                " AND entity_type = 'order' AND entity_id = :id"
            ),
            {"id": order_id},
        ).scalars()
    )


def test_a_confirmed_setup_whose_webhook_never_came_is_flagged_once_and_then_left_alone(
    db: Session, buyer: int, fake: FakeProvider
) -> None:
    """The SetupIntent succeeded but its webhook never arrived: past Stripe's retry window the
    order is flagged for review, and later runs stop spending provider calls on it."""
    setup = fake.create_setup_intent(customer_id="cus_x", idempotency_key="lost-webhook")
    fake.set_setup_intent_status(setup.id, "succeeded")
    order_id = stale_trial_order(db, buyer, setup.id)
    now = datetime.now(UTC)

    assert checkout_service.expire_abandoned_setups(db, now=now, provider=fake) == 0
    assert review_flags(db, order_id) == []  # 2 days old: its webhook may still be retried

    later = now + timedelta(days=3)
    assert checkout_service.expire_abandoned_setups(db, now=later, provider=fake) == 0
    flags = review_flags(db, order_id)
    assert len(flags) == 1
    assert flags[0]["reason"] == "setup_succeeded_without_webhook"
    assert flags[0]["setup_intent_id"] == setup.id
    assert order_status(db, order_id) == "pending"

    calls_before = len(fake.calls)
    for _ in range(3):
        assert checkout_service.expire_abandoned_setups(db, now=later + timedelta(hours=1), provider=fake) == 0
    assert fake.calls[calls_before:] == []
    assert len(review_flags(db, order_id)) == 1


def test_a_flagged_order_does_not_hide_newer_abandoned_ones(db: Session, buyer: int, fake: FakeProvider) -> None:
    setup = fake.create_setup_intent(customer_id="cus_x", idempotency_key="lost-webhook-2")
    fake.set_setup_intent_status(setup.id, "succeeded")
    flagged = stale_trial_order(db, buyer, setup.id)
    later = datetime.now(UTC) + timedelta(days=3)
    checkout_service.expire_abandoned_setups(db, now=later, provider=fake)
    abandoned = fake.create_setup_intent(customer_id="cus_x", idempotency_key="abandoned-2")
    newest = stale_trial_order(db, buyer, abandoned.id)
    assert checkout_service.expire_abandoned_setups(db, now=later, provider=fake) == 1
    assert order_status(db, newest) == "canceled"
    assert order_status(db, flagged) == "pending"
