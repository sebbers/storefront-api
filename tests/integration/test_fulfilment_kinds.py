"""mark_order_paid: quantity-N items get N keys, idempotency, and order kinds (renewal and
invoice orders paid off-session by other tracks get no keys, no discount, no receipt)."""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events
from app.domain.pricing import LineTotal, OrderTotals
from app.emails import load_template
from app.repositories import orders as orders_repo
from app.services import fulfilment
from tests.factories import make_product, make_user
from tests.factories.commerce import add_keys, emails, jobs_of

NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)


@pytest.fixture
def paid_events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    current = list(events._subscribers["order.paid"])
    monkeypatch.setitem(events._subscribers, "order.paid", [*current, lambda session, **data: seen.append(data)])
    return seen


def make_order(
    db: Session,
    *,
    kind: str,
    product_id: int,
    price_id: int,
    quantity: int = 1,
    unit: int = 1000,
    delivers: bool = True,
) -> orders_repo.Order:
    user = make_user(db)
    line = LineTotal(
        price_id, product_id, "Editor Pro", "one_time", unit, quantity, unit * quantity, 0, 0, None, unit * quantity
    )
    totals = OrderTotals((line,), unit * quantity, 0, 0, unit * quantity)
    order = orders_repo.insert_order(
        db,
        user_id=user,
        kind=kind,
        totals=totals,
        cart_id=None,
        discount_id=None,
        billing_address=None,
        tax_detail=None,
    )
    orders_repo.insert_item(db, order.id, line, tax_jurisdiction=None, delivers_license_key=delivers)
    return order


def test_quantity_n_item_gets_n_keys(db: Session) -> None:
    product, price = make_product(db, license=True)
    keys = add_keys(db, product, 5)
    order = make_order(db, kind="checkout", product_id=product, price_id=price, quantity=3)

    assert fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None) is True

    (item,) = orders_repo.items(db, order.id)
    assert item.quantity == 3
    rows = db.execute(text("SELECT key, order_item_id FROM license_keys WHERE order_item_id IS NOT NULL ORDER BY id"))
    assert [(r.key, r.order_item_id) for r in rows] == [(k, item.id) for k in keys[:3]]


def test_quantity_n_with_short_pool_flags_the_missing_keys_and_tops_up_later(db: Session) -> None:
    product, price = make_product(db, license=True)
    add_keys(db, product, 2)
    order = make_order(db, kind="checkout", product_id=product, price_id=price, quantity=3)

    fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None)

    (shortage,) = jobs_of(db, "license_key_shortage")
    assert [i["missing"] for i in shortage.payload["items"]] == [1]
    (receipt,) = emails(db, "receipt")
    assert receipt.payload["context"]["keys_pending"] is True

    add_keys(db, product, 1)
    result = fulfilment.assign_license_keys(db, orders_repo.items(db, order.id), now=NOW)
    assert result.shortages == [] and sum(len(v) for v in result.keys.values()) == 1
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 3


def test_paying_twice_does_nothing_the_second_time(db: Session, paid_events: list[dict[str, Any]]) -> None:
    product, price = make_product(db, license=True)
    add_keys(db, product, 3)
    order = make_order(db, kind="checkout", product_id=product, price_id=price)

    assert fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None) is True
    # `order` is now a stale copy (status pending): it must still not pay twice.
    assert fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None) is False

    assert len(paid_events) == 1
    assert len(emails(db, "receipt")) == 1
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 1
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'order.paid'")).scalar_one() == 1


@pytest.mark.parametrize("kind", ["renewal", "invoice"])
def test_off_session_orders_get_no_keys_and_no_checkout_receipt(
    db: Session, paid_events: list[dict[str, Any]], kind: str
) -> None:
    product, price = make_product(db, license=True)
    add_keys(db, product, 2)
    order = make_order(db, kind=kind, product_id=product, price_id=price)

    assert fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None) is True

    assert orders_repo.get(db, order.id).status == "paid"  # type: ignore[union-attr]
    assert paid_events == [{"order_id": order.id, "user_id": order.user_id}]
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 0
    assert emails(db, "receipt") == [] and jobs_of(db, "license_key_shortage") == []
    assert fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None) is False
    assert len(paid_events) == 1


def test_redemption_orders_get_keys_and_a_redemption_receipt(db: Session) -> None:
    product, price = make_product(db, license=True)
    (key,) = add_keys(db, product, 1)
    order = make_order(db, kind="redemption", product_id=product, price_id=price, unit=0)

    fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None)

    (receipt,) = emails(db, "receipt")
    ctx = receipt.payload["context"]
    assert ctx["kind"] == "redemption" and ctx["license_keys"][0]["key"] == key
    subject, body, _ = load_template("receipt")(ctx)
    assert subject == f"Your order {order.number} is ready" and "redeemed order" in body
