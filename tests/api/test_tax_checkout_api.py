"""Real tax (no monkeypatched quote_tax) flowing through the checkout quote and order snapshots."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.common import Address
from app.services import tax_lookup
from app.services.tax_lookup import ServiceAnswer, hash_for
from tests.factories import login, make_product, make_user
from tests.factories.commerce import ADDRESS, add_to_cart, checkout, make_fake, order_row, provider_override
from tests.factories.tax import StubService, cache_into, make_rate


@pytest.fixture(autouse=True)
def _no_configured_service(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_into(db, monkeypatch)
    monkeypatch.setattr(tax_lookup, "default_service", lambda: None)


@pytest.fixture
def shop(client: TestClient, db: Session) -> Iterator[TestClient]:
    with provider_override(client, make_fake()) as c:
        login(c, db, make_user(db))
        yield c


def test_quote_shows_per_line_tax_for_the_address(shop: TestClient, db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725)
    add_to_cart(shop, make_product(db, amount_cents=999)[1], quantity=3)
    add_to_cart(shop, make_product(db, amount_cents=10)[1])

    quote = shop.post("/api/v1/checkout/quote", json={"billing_address": ADDRESS}).json()
    assert [li["tax_cents"] for li in quote["lines"]] == [217, 1]  # per line, half-up
    assert [li["tax_rate_bps"] for li in quote["lines"]] == [725, 725]
    assert quote["tax_cents"] == 218 and quote["tax_jurisdiction"] == "California"
    assert quote["total_cents"] == 2997 + 10 + 218


def test_quote_without_a_registered_rate_has_no_tax(shop: TestClient, db: Session) -> None:
    make_rate(db, jurisdiction="Oregon", region="OR", rate_bps=100)
    add_to_cart(shop, make_product(db, amount_cents=5000)[1])
    quote = shop.post("/api/v1/checkout/quote", json={"billing_address": ADDRESS}).json()
    assert quote["tax_cents"] == 0 and quote["tax_jurisdiction"] is None


def test_order_snapshots_rate_jurisdiction_and_detail(shop: TestClient, db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725)
    make_rate(db, jurisdiction="Springfield District", rate_bps=950, postal_code=ADDRESS["postal_code"])
    add_to_cart(shop, make_product(db, amount_cents=10000)[1])

    order = order_row(db, checkout(shop)["order_number"])
    assert (order.subtotal_cents, order.tax_cents, order.total_cents) == (10000, 950, 10950)
    assert order.tax_detail == {
        "source": "postal_fallback",
        "rate_bps": 950,
        "jurisdiction": "Springfield District",
        "address_hash": hash_for(Address(**ADDRESS)).hex(),
        "tz": "America/Los_Angeles",
    }
    item = db.execute(text("SELECT * FROM order_items WHERE order_id = :o"), {"o": order.id}).one()
    assert (item.tax_cents, item.tax_rate_bps, item.tax_jurisdiction) == (950, 950, "Springfield District")

    # Changing the rate later never rewrites the order (snapshots).
    db.execute(text("UPDATE tax_rates SET rate_bps = 100"))
    item = db.execute(text("SELECT * FROM order_items WHERE order_id = :o"), {"o": order.id}).one()
    assert item.tax_rate_bps == 950 and item.tax_cents == 950


def test_checkout_with_the_rate_service(shop: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = StubService(answer=ServiceAnswer("Springfield via service", 800))
    monkeypatch.setattr(tax_lookup, "default_service", lambda: svc)
    add_to_cart(shop, make_product(db, amount_cents=2500)[1])

    order = order_row(db, checkout(shop)["order_number"])
    assert order.tax_cents == 200 and order.tax_detail["source"] == "service"
    assert len(svc.calls) == 1
    # Checkout commits, so the service answer is now cached for the next quote of this address.
    cached = db.execute(
        text("SELECT jurisdiction, rate_bps, source FROM tax_lookups WHERE address_hash = :h"),
        {"h": hash_for(Address(**ADDRESS))},
    ).one()
    assert tuple(cached) == ("Springfield via service", 800, "service")
    add_to_cart(shop, make_product(db, amount_cents=1000)[1])  # the first cart was converted
    quote = shop.post("/api/v1/checkout/quote", json={"billing_address": ADDRESS}).json()
    assert quote["tax_jurisdiction"] == "Springfield via service" and len(svc.calls) == 1
