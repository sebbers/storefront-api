"""C9 for deliverables: whether an item delivers a license key and its download URL are
snapshotted at checkout. Editing the product afterwards changes neither fulfilment, the
receipt, nor the order detail."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.fake import FakeProvider
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_keys,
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
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


def pay(shop: TestClient, db: Session, fake: FakeProvider, number: str) -> None:
    assert send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number)).status_code == 200
    run_jobs(db, kinds={"process_webhook"})


def test_c9_deliverables_are_snapshotted_at_checkout(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    login(shop, db, make_user(db))
    product, price = make_product(db, name="Editor Pro", license=True, amount_cents=4900)
    db.execute(text("UPDATE products SET download_url = 'https://dl.example.com/v1' WHERE id = :p"), {"p": product})
    keys = add_keys(db, product, 2)
    add_to_cart(shop, price, 2)
    number = checkout(shop)["order_number"]

    item = db.execute(
        text("SELECT delivers_license_key, download_url FROM order_items WHERE order_id = :o"),
        {"o": order_row(db, number).id},
    ).one()
    assert (item.delivers_license_key, item.download_url) == (True, "https://dl.example.com/v1")

    # After checkout, the merchant stops shipping keys and moves the download.
    db.execute(
        text(
            "UPDATE products SET delivers_license_key = false, download_url = 'https://dl.example.com/v2' WHERE id = :p"
        ),
        {"p": product},
    )
    pay(shop, db, fake, number)

    assigned = db.execute(text("SELECT key FROM license_keys WHERE order_item_id IS NOT NULL ORDER BY id")).scalars()
    assert list(assigned) == keys  # the snapshot said this item delivers keys
    (receipt,) = emails(db, "receipt")
    assert receipt.payload["context"]["downloads"] == [
        {"product_name": "Editor Pro", "url": "https://dl.example.com/v1"}
    ]
    detail = shop.get(f"/api/v1/account/orders/{number}").json()
    (line,) = detail["items"]
    assert line["download_url"] == "https://dl.example.com/v1"
    assert sorted(line["license_keys"]) == sorted(keys)


def test_c9_product_that_starts_delivering_keys_later_does_not_change_old_orders(
    shop: TestClient, db: Session, fake: FakeProvider
) -> None:
    login(shop, db, make_user(db))
    product, price = make_product(db, license=False, amount_cents=4900)
    add_keys(db, product, 1)
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]

    db.execute(
        text("UPDATE products SET delivers_license_key = true, download_url = 'https://x.example' WHERE id = :p"),
        {"p": product},
    )
    pay(shop, db, fake, number)

    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 0
    detail = shop.get(f"/api/v1/account/orders/{number}").json()
    assert detail["status"] == "paid" and detail["license_keys_pending"] is False
    assert detail["items"][0]["download_url"] is None
