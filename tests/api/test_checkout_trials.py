"""Free trials at checkout and saved cards.

A recurring line whose price has trial_days > 0 costs $0 today. A $0 order with such a line
still collects the card: mode "setup" with a SetupIntent, paid by setup_intent.succeeded.
Cards are saved (and become the user's default) before "order.paid" fires, fetched from the
provider before the webhook job locks anything."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events
from app.handlers import payments as payment_handlers
from app.payments.fake import FakeProvider
from app.repositories import payments as payments_repo
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    ADDRESS,
    add_to_cart,
    checkout,
    emails,
    intent_object,
    make_fake,
    order_row,
    provider_override,
    run_jobs,
    send_webhook,
)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    """One FakeProvider for the API and the webhook job handler (which calls get_provider())."""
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


@pytest.fixture
def cards_at_order_paid(monkeypatch: pytest.MonkeyPatch, db: Session) -> list[list[Any]]:
    """What an "order.paid" subscriber (subscriptions) sees in payment_methods."""
    seen: list[list[Any]] = []

    def look(session: Session, *, order_id: int, user_id: int) -> None:
        seen.append(
            list(
                session.execute(
                    text("SELECT provider_payment_method_id, is_default FROM payment_methods WHERE user_id = :u"),
                    {"u": user_id},
                ).all()
            )
        )

    monkeypatch.setitem(events._subscribers, "order.paid", [*events._subscribers["order.paid"], look])
    return seen


def trial_price(db: Session, *, amount: int = 1500, trial_days: int = 14) -> int:
    _, price = make_product(
        db, name="Pro plan", amount_cents=amount, kind="recurring", interval="month", trial_days=trial_days
    )
    return price


def setup_object(db: Session, number: str, pm: str = "pm_card_visa", **extra: Any) -> dict[str, Any]:
    order = order_row(db, number)
    customer = db.execute(text("SELECT stripe_customer_id FROM users WHERE id = :u"), {"u": order.user_id}).scalar()
    return {
        "id": "seti_fake_test",
        "object": "setup_intent",
        "status": "succeeded",
        "payment_method": pm,
        "customer": customer,
        "metadata": {"order_id": str(order.id), "idempotency_key": f"order:{order.id}:seti"},
        **extra,
    }


def deliver(shop: TestClient, db: Session, fake: FakeProvider, event_type: str, obj: dict[str, Any]) -> None:
    assert send_webhook(shop, fake, event_type, obj).status_code == 200
    run_jobs(db, kinds={"process_webhook"})


def cards(db: Session, user: int) -> list[Any]:
    return list(
        db.execute(
            text(
                "SELECT provider_payment_method_id, brand, last4, exp_month, exp_year, is_default, provider"
                " FROM payment_methods WHERE user_id = :u ORDER BY id"
            ),
            {"u": user},
        ).all()
    )


# --- pricing -------------------------------------------------------------------------------


def test_cart_and_quote_price_a_trial_line_at_zero_today(shop: TestClient, db: Session, buyer: int) -> None:
    price = trial_price(db)
    cart = add_to_cart(shop, price, 2)
    (line,) = cart["items"]
    assert (line["unit_amount_cents"], line["trial_days"], line["subtotal_cents"]) == (1500, 14, 0)
    assert cart["total_cents"] == 0

    quote = shop.post("/api/v1/checkout/quote", json={"billing_address": ADDRESS}).json()
    (qline,) = quote["lines"]
    assert (qline["unit_amount_cents"], qline["trial_days"], qline["line_total_cents"]) == (0, 14, 0)
    assert quote["total_cents"] == 0


# --- setup mode ----------------------------------------------------------------------------


def test_trial_only_order_returns_a_setup_intent(shop: TestClient, db: Session, buyer: int, fake: FakeProvider) -> None:
    add_to_cart(shop, trial_price(db))
    key = "trial-checkout-0001"
    body = checkout(shop, key)

    assert body["mode"] == "setup" and body["status"] == "pending" and body["total_cents"] == 0
    assert body["client_secret"].startswith("seti_fake_") and body["client_secret"].endswith("_secret")
    order = order_row(db, body["order_number"])
    assert order.status == "pending" and order.paid_at is None
    item = db.execute(
        text("SELECT unit_amount_cents, price_kind FROM order_items WHERE order_id = :o"), {"o": order.id}
    )
    assert tuple(item.one()) == (0, "recurring")
    assert db.execute(text("SELECT count(*) FROM payments")).scalar_one() == 0
    assert fake.count("payment_intent") == 0 and fake.count("setup_intent") == 1
    (_, call) = next(c for c in fake.calls if c[0] == "create_setup_intent")
    assert call["idempotency_key"] == f"order:{order.id}:seti" and call["customer_id"].startswith("cus_fake_")

    replay = shop.post("/api/v1/checkout", json={"billing_address": ADDRESS}, headers={"Idempotency-Key": key})
    assert replay.status_code == 201 and replay.json() == body
    assert fake.count("setup_intent") == 1


def test_setup_succeeded_saves_the_card_then_pays_the_order(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, cards_at_order_paid: list[list[Any]]
) -> None:
    add_to_cart(shop, trial_price(db))
    number = checkout(shop)["order_number"]

    deliver(shop, db, fake, "setup_intent.succeeded", setup_object(db, number))

    order = order_row(db, number)
    assert order.status == "paid" and order.paid_at is not None
    assert [tuple(c) for c in cards(db, buyer)] == [("pm_card_visa", "visa", "4242", 12, 2030, True, "fake")]
    assert cards_at_order_paid == [[("pm_card_visa", True)]]  # saved before order.paid
    (receipt,) = emails(db, "receipt")
    assert receipt.payload["context"]["total_cents"] == 0
    actions = db.execute(text("SELECT action FROM audit_log ORDER BY id")).scalars().all()
    assert actions.index("payment_method.saved") < actions.index("order.paid")
    assert ("get_payment_method", {"pm": "pm_card_visa"}) in fake.calls

    # Redelivered (a new event id, same setup intent): nothing changes.
    deliver(shop, db, fake, "setup_intent.succeeded", setup_object(db, number))
    assert len(cards(db, buyer)) == 1 and len(emails(db, "receipt")) == 1 and len(cards_at_order_paid) == 1


def test_setup_for_an_order_with_a_charge_is_flagged_not_paid(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    add_to_cart(shop, make_product(db, amount_cents=2500)[1])
    number = checkout(shop)["order_number"]

    deliver(shop, db, fake, "setup_intent.succeeded", setup_object(db, number))

    assert order_row(db, number).status == "pending"
    assert cards(db, buyer) == []
    note = db.execute(text("SELECT last_error FROM webhook_events")).scalar_one()
    assert note == "needs_review: setup_for_charged_order"


def test_setup_for_another_customer_is_flagged(shop: TestClient, db: Session, buyer: int, fake: FakeProvider) -> None:
    add_to_cart(shop, trial_price(db))
    number = checkout(shop)["order_number"]
    deliver(shop, db, fake, "setup_intent.succeeded", setup_object(db, number, customer="cus_someone_else"))
    assert order_row(db, number).status == "pending" and cards(db, buyer) == []


def test_setup_after_cancel_is_flagged(shop: TestClient, db: Session, buyer: int, fake: FakeProvider) -> None:
    add_to_cart(shop, trial_price(db))
    number = checkout(shop)["order_number"]
    db.execute(text("UPDATE orders SET status = 'canceled'"))
    deliver(shop, db, fake, "setup_intent.succeeded", setup_object(db, number))
    assert order_row(db, number).status == "canceled" and cards(db, buyer) == []


def test_free_recurring_price_needs_no_card(shop: TestClient, db: Session, buyer: int, fake: FakeProvider) -> None:
    _, price = make_product(db, amount_cents=0, kind="recurring", interval="month")
    add_to_cart(shop, price)
    body = checkout(shop)
    assert body["mode"] == "none" and body["status"] == "paid" and body["client_secret"] is None
    assert fake.count("setup_intent") == 0


# --- payment mode with a recurring line ------------------------------------------------------


def test_trial_plus_one_time_item_charges_only_the_item(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, cards_at_order_paid: list[list[Any]]
) -> None:
    add_to_cart(shop, trial_price(db))
    add_to_cart(shop, make_product(db, amount_cents=4900)[1])
    body = checkout(shop)
    assert body["mode"] == "payment" and body["total_cents"] == 4900
    assert body["client_secret"].startswith("pi_fake_")

    deliver(
        shop,
        db,
        fake,
        "payment_intent.succeeded",
        intent_object(db, body["order_number"], payment_method="pm_card_mastercard"),
    )

    assert order_row(db, body["order_number"]).status == "paid"
    assert [(c.provider_payment_method_id, c.brand, c.is_default) for c in cards(db, buyer)] == [
        ("pm_card_mastercard", "mastercard", True)
    ]
    assert cards_at_order_paid == [[("pm_card_mastercard", True)]]


def test_card_is_fetched_before_the_webhook_is_locked(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    order_of_calls: list[str] = []
    real_lock, real_fetch = payments_repo.lock_event, fake.get_payment_method
    monkeypatch.setattr(
        payments_repo, "lock_event", lambda *a, **k: order_of_calls.append("lock") or real_lock(*a, **k)
    )
    monkeypatch.setattr(fake, "get_payment_method", lambda pm: order_of_calls.append("fetch") or real_fetch(pm))

    add_to_cart(shop, make_product(db, amount_cents=1500, kind="recurring", interval="month")[1])
    number = checkout(shop)["order_number"]
    deliver(shop, db, fake, "payment_intent.succeeded", intent_object(db, number, payment_method="pm_card_visa"))

    assert order_of_calls == ["fetch", "lock"]
    assert len(cards(db, buyer)) == 1


def test_one_time_orders_save_no_card(shop: TestClient, db: Session, buyer: int, fake: FakeProvider) -> None:
    add_to_cart(shop, make_product(db, amount_cents=1500)[1])
    number = checkout(shop)["order_number"]
    deliver(shop, db, fake, "payment_intent.succeeded", intent_object(db, number, payment_method="pm_card_visa"))
    assert order_row(db, number).status == "paid"
    assert cards(db, buyer) == [] and not any(c[0] == "get_payment_method" for c in fake.calls)


def test_card_entered_at_checkout_becomes_the_default_before_order_paid(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, cards_at_order_paid: list[list[Any]]
) -> None:
    """The subscriptions track starts the subscription with the user's default card on
    "order.paid": it must be the card just entered, not an older one (which may have expired)."""
    db.execute(
        text(
            "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4, is_default)"
            " VALUES (:u, 'fake', 'pm_existing', 'visa', '1111', true)"
        ),
        {"u": buyer},
    )
    recurring = make_product(db, amount_cents=1500, kind="recurring", interval="month")[1]
    add_to_cart(shop, recurring)
    first = checkout(shop)["order_number"]
    deliver(shop, db, fake, "payment_intent.succeeded", intent_object(db, first, payment_method="pm_card_visa"))
    assert [(c.provider_payment_method_id, c.is_default) for c in cards(db, buyer)] == [
        ("pm_existing", False),
        ("pm_card_visa", True),
    ]
    assert sorted(cards_at_order_paid[-1]) == [("pm_card_visa", True), ("pm_existing", False)]


def test_known_card_used_again_is_not_duplicated_and_becomes_the_default_again(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    recurring = make_product(db, amount_cents=1500, kind="recurring", interval="month")[1]
    add_to_cart(shop, recurring)
    first = checkout(shop)["order_number"]
    deliver(shop, db, fake, "payment_intent.succeeded", intent_object(db, first, payment_method="pm_card_visa"))
    add_to_cart(shop, make_product(db, amount_cents=2000, kind="recurring", interval="month")[1])
    second = checkout(shop)["order_number"]
    deliver(shop, db, fake, "payment_intent.succeeded", intent_object(db, second, payment_method="pm_card_mastercard"))
    assert [(c.provider_payment_method_id, c.is_default) for c in cards(db, buyer)] == [
        ("pm_card_visa", False),
        ("pm_card_mastercard", True),
    ]

    add_to_cart(shop, make_product(db, amount_cents=2500, kind="recurring", interval="year")[1])
    third = checkout(shop)["order_number"]
    deliver(shop, db, fake, "payment_intent.succeeded", intent_object(db, third, payment_method="pm_card_visa"))
    assert order_row(db, third).status == "paid"
    assert [(c.provider_payment_method_id, c.is_default) for c in cards(db, buyer)] == [
        ("pm_card_visa", True),
        ("pm_card_mastercard", False),
    ]
    actions = (
        db.execute(text("SELECT action FROM audit_log WHERE entity_type = 'payment_method' ORDER BY id"))
        .scalars()
        .all()
    )
    assert actions == ["payment_method.saved", "payment_method.saved", "payment_method.made_default"]


def test_card_saved_by_another_user_is_not_taken_over(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    other = make_user(db, email="other@example.com")
    db.execute(
        text(
            "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4, is_default)"
            " VALUES (:u, 'fake', 'pm_card_visa', 'visa', '4242', false)"
        ),
        {"u": other},
    )
    add_to_cart(shop, make_product(db, amount_cents=1500, kind="recurring", interval="month")[1])
    number = checkout(shop)["order_number"]
    deliver(shop, db, fake, "payment_intent.succeeded", intent_object(db, number, payment_method="pm_card_visa"))
    assert order_row(db, number).status == "paid"
    assert cards(db, buyer) == []
    assert [c.is_default for c in cards(db, other)] == [False]


def test_setup_without_a_payment_method_does_not_start_the_trial(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, cards_at_order_paid: list[list[Any]]
) -> None:
    add_to_cart(shop, trial_price(db))
    number = checkout(shop)["order_number"]
    obj = setup_object(db, number)
    del obj["payment_method"]
    deliver(shop, db, fake, "setup_intent.succeeded", obj)
    deliver(shop, db, fake, "setup_intent.succeeded", {**setup_object(db, number), "payment_method": None})

    assert order_row(db, number).status == "pending"
    assert cards(db, buyer) == [] and cards_at_order_paid == []
    notes = db.execute(text("SELECT last_error FROM webhook_events ORDER BY id")).scalars().all()
    assert notes == ["needs_review: setup_without_payment_method"] * 2
    reasons = (
        db.execute(text("SELECT after->>'reason' FROM audit_log WHERE action = 'order.needs_review'")).scalars().all()
    )
    assert reasons == ["setup_without_payment_method"] * 2


def test_expanded_payment_method_object_is_accepted(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    add_to_cart(shop, trial_price(db))
    number = checkout(shop)["order_number"]
    deliver(shop, db, fake, "setup_intent.succeeded", setup_object(db, number, pm={"id": "pm_card_visa"}))  # type: ignore[arg-type]
    assert order_row(db, number).status == "paid" and len(cards(db, buyer)) == 1


def test_provider_failure_fetching_the_card_retries_the_job(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.payments.provider import ProviderError

    add_to_cart(shop, trial_price(db))
    number = checkout(shop)["order_number"]

    def down(pm: str) -> Any:
        raise ProviderError("api_connection_error", "Stripe is down")

    monkeypatch.setattr(fake, "get_payment_method", down)
    assert send_webhook(shop, fake, "setup_intent.succeeded", setup_object(db, number)).status_code == 200
    with pytest.raises(ProviderError):
        run_jobs(db, kinds={"process_webhook"})
    event = db.execute(text("SELECT processed_at, last_error FROM webhook_events")).one()
    assert event.processed_at is None and "Stripe is down" in event.last_error
    assert order_row(db, number).status == "pending"


# --- abandoned free-trial checkouts ---------------------------------------------------------


def _age(db: Session, number: str, hours: int) -> None:
    db.execute(
        text("UPDATE orders SET created_at = now() - make_interval(hours => :h) WHERE number = :n"),
        {"h": hours, "n": number},
    )


def test_trial_order_whose_card_never_comes_is_canceled_after_a_day(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider, cards_at_order_paid: list[list[Any]]
) -> None:
    from datetime import UTC, datetime

    from app.clock import FrozenClock
    from app.jobs.registry import get_handler, periodic_jobs

    add_to_cart(shop, trial_price(db))
    key = "abandoned-trial-checkout"
    stale = checkout(shop, key=key)["order_number"]
    _age(db, stale, 25)
    add_to_cart(shop, trial_price(db, amount=900))
    fresh = checkout(shop)["order_number"]
    _age(db, fresh, 2)
    add_to_cart(shop, make_product(db, amount_cents=0)[1])
    free = checkout(shop)["order_number"]  # $0, no card needed: paid at once
    _age(db, free, 48)

    assert "checkout_expire_setups" in {p.kind for p in periodic_jobs()}
    handler = get_handler("checkout_expire_setups")
    assert handler is not None
    handler(db, {"bucket": 1}, FrozenClock(datetime.now(UTC)))

    assert order_row(db, stale).status == "canceled"
    assert order_row(db, fresh).status == "pending"
    assert order_row(db, free).status == "paid"
    reasons = (
        db.execute(
            text("SELECT after->>'reason' FROM audit_log WHERE action = 'order.canceled' AND entity_id = :id"),
            {"id": order_row(db, stale).id},
        )
        .scalars()
        .all()
    )
    assert reasons == ["setup_abandoned"]

    # The client replaying its checkout gets 409, not the SetupIntent of a dead order.
    res = shop.post("/api/v1/checkout", json={"billing_address": ADDRESS}, headers={"Idempotency-Key": key})
    assert res.status_code == 409 and res.json()["error"]["code"] == "order_canceled"

    # A card confirmed after that does not start the trial: it is flagged.
    paid_before = len(cards_at_order_paid)  # the $0 order above was paid
    deliver(shop, db, fake, "setup_intent.succeeded", setup_object(db, stale))
    assert order_row(db, stale).status == "canceled" and len(cards_at_order_paid) == paid_before
    assert cards(db, buyer) == []
    assert db.execute(text("SELECT last_error FROM webhook_events")).scalar() == "needs_review: setup_after_cancel"

    # Running the job again changes nothing.
    assert payment_handlers.checkout.expire_abandoned_setups(db, now=datetime.now(UTC)) == 0
