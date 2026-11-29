"""C9: prices and names on old orders never change."""

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import login, make_product, make_user
from tests.factories.commerce import add_to_cart, checkout, make_fake, mount_account_orders, provider_override


def test_c9_renaming_product_or_deactivating_price_keeps_order_items(client: TestClient, db: Session) -> None:
    with provider_override(client, make_fake()) as shop:
        mount_account_orders(shop)
        login(shop, db, make_user(db))
        product, price = make_product(db, name="Editor Pro", amount_cents=4900)
        add_to_cart(shop, price, 2)
        number = checkout(shop)["order_number"]
        before = shop.get(f"/api/v1/account/orders/{number}").json()

        # The merchant renames the product, retires the price and sells a new one.
        db.execute(text("UPDATE products SET name = 'Editor Pro 2' WHERE id = :p"), {"p": product})
        db.execute(text("UPDATE prices SET active = false WHERE id = :id"), {"id": price})
        db.execute(
            text("INSERT INTO prices (product_id, amount_cents, kind) VALUES (:p, 9900, 'one_time')"), {"p": product}
        )

        after = shop.get(f"/api/v1/account/orders/{number}").json()

    assert after == before
    (item,) = after["items"]
    assert (item["product_name"], item["unit_amount_cents"], item["quantity"], item["line_total_cents"]) == (
        "Editor Pro",
        4900,
        2,
        9800,
    )
    assert after["total_cents"] == 9800
    row = db.execute(text("SELECT product_name, unit_amount_cents, price_id FROM order_items")).one()
    assert (row.product_name, row.unit_amount_cents, row.price_id) == ("Editor Pro", 4900, price)


def test_c9_prices_are_immutable_in_the_database(db: Session) -> None:
    """The trigger from 0002 is what lets order items point at price_id safely."""
    import pytest
    from sqlalchemy.exc import DBAPIError

    _, price = make_product(db, amount_cents=4900)
    with pytest.raises(DBAPIError, match="immutable"), db.begin_nested():
        db.execute(text("UPDATE prices SET amount_cents = 1 WHERE id = :id"), {"id": price})
