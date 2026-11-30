"""GET /config/public, and the dev-only fake payment endpoints (POST /dev/fake-payments/...)
that complete a checkout through the normal webhook path without Stripe keys."""

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api import dev as dev_api
from app.api import public_config
from app.config import Settings
from app.handlers import payments as payment_handlers
from app.main import create_app
from app.payments.fake import FakeProvider
from tests.factories import login, make_product, make_user
from tests.factories.commerce import add_to_cart, checkout, make_fake, order_row, provider_override

DEV = "/api/v1/dev/fake-payments"


# --- GET /config/public ----------------------------------------------------------------------


def test_public_config_in_dev_and_tests(client: TestClient) -> None:
    res = client.get("/api/v1/config/public")
    assert res.status_code == 200
    body = res.json()
    assert body["payment_provider"] == "fake" and body["stripe_publishable_key"] is None
    assert body["app_name"] == "Tillset"
    assert isinstance(body["github_oauth_enabled"], bool)


def test_public_config_with_stripe_and_github() -> None:
    settings = Settings(
        payment_provider="stripe",
        stripe_publishable_key="pk_test_123",
        github_client_id="gh-id",
        github_client_secret="gh-secret",
    )
    out = public_config.public_config(settings)
    assert out.model_dump() == {
        "payment_provider": "stripe",
        "stripe_publishable_key": "pk_test_123",
        "app_name": "Tillset",
        "github_oauth_enabled": True,
    }
    # The fake provider never hands out a Stripe key, and GitHub needs both halves.
    fake = public_config.public_config(Settings(stripe_publishable_key="pk_test_123", github_client_id="gh-id"))
    assert (fake.stripe_publishable_key, fake.github_oauth_enabled) == (None, False)


def test_public_config_operation_id(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    assert paths["/api/v1/config/public"]["get"]["operationId"] == "getPublicConfig"


# --- the dev routes exist only with the fake provider, outside prod --------------------------


@pytest.mark.parametrize(
    "settings",
    [
        Settings(env="prod"),
        Settings(env="dev", payment_provider="stripe"),
        Settings(env="prod", payment_provider="fake"),
    ],
)
def test_dev_routes_are_not_built_in_prod_or_with_stripe(settings: Settings) -> None:
    assert dev_api.build_router(settings) is None


def test_dev_routes_are_not_mounted_in_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the prod config the module has no router, so discovery mounts nothing under /dev."""
    monkeypatch.setattr(dev_api, "router", dev_api.build_router(Settings(env="prod")))
    app = create_app()
    paths = {getattr(r, "path", "") for r in app.routes}
    assert not any("/dev/" in p for p in paths)
    assert not any("/dev/" in p for p in app.openapi()["paths"])
    with TestClient(app, headers={"X-Requested-With": "storefront"}) as c:
        assert c.post(f"{DEV}/SF-1/succeed").status_code == 404


def test_dev_routes_are_mounted_in_dev(client: TestClient) -> None:
    assert isinstance(client.app, FastAPI)
    ops = {
        op["operationId"]
        for path, item in client.get("/api/v1/openapi.json").json()["paths"].items()
        if path.startswith(DEV)
        for op in item.values()
    }
    assert ops == {"devSucceedFakePayment", "devFailFakePayment", "devSucceedFakeSetup"}
    for settings in (Settings(env="dev"), Settings(env="test")):
        assert dev_api.build_router(settings) is not None


# --- the dev routes drive the real webhook path ----------------------------------------------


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
    user = make_user(db, email="demo@example.com")
    login(shop, db, user)
    return user


def test_succeed_pays_the_order_through_the_webhook(shop: TestClient, db: Session, buyer: int) -> None:
    _, price = make_product(db, amount_cents=2500)
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]

    res = shop.post(f"{DEV}/{number}/succeed")
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["order_number"], body["order_status"], body["event_type"]) == (
        number,
        "paid",
        "payment_intent.succeeded",
    )
    assert order_row(db, number).status == "paid"
    stored = db.execute(
        text("SELECT processed_at, type FROM webhook_events WHERE event_id = :e"), {"e": body["event_id"]}
    )
    row = stored.one()
    assert row.processed_at is not None and row.type == "payment_intent.succeeded"
    payment = db.execute(text("SELECT status FROM payments WHERE order_id = :o"), {"o": order_row(db, number).id})
    assert payment.scalar_one() == "succeeded"
    # The queued process_webhook job is a no-op when a worker gets to it (C1).
    jobs = db.execute(text("SELECT count(*) FROM jobs WHERE kind = 'process_webhook'")).scalar_one()
    assert jobs == 1

    again = shop.post(f"{DEV}/{number}/succeed")
    assert again.status_code == 200 and again.json()["order_status"] == "paid"
    receipts = db.execute(text("SELECT count(*) FROM jobs WHERE payload->>'template' = 'receipt'")).scalar_one()
    assert receipts == 1


def test_fail_fails_the_order(shop: TestClient, db: Session, buyer: int) -> None:
    _, price = make_product(db, amount_cents=2500)
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]
    res = shop.post(f"{DEV}/{number}/fail")
    assert res.status_code == 200 and res.json()["order_status"] == "failed"
    failure = db.execute(
        text("SELECT status, failure_code FROM payments WHERE order_id = :o"), {"o": order_row(db, number).id}
    )
    assert tuple(failure.one()) == ("failed", "card_declined")


def test_setup_succeed_starts_the_trial_with_a_saved_card(
    shop: TestClient, db: Session, buyer: int, fake: FakeProvider
) -> None:
    _, price = make_product(db, amount_cents=1500, kind="recurring", interval="month", trial_days=14)
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]
    res = shop.post(f"{DEV}/{number}/setup-succeed")
    assert res.status_code == 200, res.text
    assert res.json()["order_status"] == "paid"
    sub = db.execute(text("SELECT status, payment_method_id FROM subscriptions WHERE user_id = :u"), {"u": buyer}).one()
    assert sub.status == "trialing" and sub.payment_method_id is not None
    card = db.execute(
        text("SELECT provider_payment_method_id, is_default FROM payment_methods WHERE user_id = :u"), {"u": buyer}
    ).one()
    assert (card.provider_payment_method_id, card.is_default) == (f"pm_card_visa_u{buyer}", True)


def test_a_second_demo_user_gets_their_own_card(shop: TestClient, db: Session, buyer: int) -> None:
    _, price = make_product(db, amount_cents=1500, kind="recurring", interval="month", trial_days=14)
    add_to_cart(shop, price)
    assert shop.post(f"{DEV}/{checkout(shop)['order_number']}/setup-succeed").json()["order_status"] == "paid"
    second = make_user(db, email="demo2@example.com")
    login(shop, db, second)
    add_to_cart(shop, price)
    assert shop.post(f"{DEV}/{checkout(shop)['order_number']}/setup-succeed").json()["order_status"] == "paid"


def test_only_the_orders_owner_can_complete_it(shop: TestClient, db: Session, buyer: int) -> None:
    _, price = make_product(db, amount_cents=2500)
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]
    login(shop, db, make_user(db, email="intruder@example.com"))
    res = shop.post(f"{DEV}/{number}/succeed")
    assert res.status_code == 404
    assert order_row(db, number).status == "pending"


def test_requires_login(client: TestClient) -> None:
    assert client.post(f"{DEV}/SF-1/succeed").status_code == 401


def test_setup_succeed_on_an_order_without_a_setup_intent_is_409(shop: TestClient, db: Session, buyer: int) -> None:
    _, price = make_product(db, amount_cents=2500)
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]
    res = shop.post(f"{DEV}/{number}/setup-succeed")
    assert res.status_code == 409 and res.json()["error"]["code"] == "no_setup_intent"
