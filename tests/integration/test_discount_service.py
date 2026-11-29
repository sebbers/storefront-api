"""services/discounts: evaluate_discount against real rows, record_redemption bookkeeping,
and the checkout path end to end (apply code, check out, pay, redemption counted once)."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.lines import PricedLine
from app.errors import AppError
from app.repositories import orders as orders_repo
from app.services import discounts, fulfilment
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_to_cart,
    checkout,
    intent_object,
    make_fake,
    order_row,
    provider_override,
    run_jobs,
    send_webhook,
)
from tests.factories.promotions import NOW, audit_rows, discount_row, make_discount, make_order


def pl(product_id: int, unit: int, qty: int = 1) -> PricedLine:
    return PricedLine(
        price_id=product_id * 100,
        product_id=product_id,
        product_name=f"P{product_id}",
        price_kind="one_time",
        unit_amount_cents=unit,
        quantity=qty,
    )


def error_code(db: Session, code: str, lines: list[PricedLine], user_id: int | None = None) -> str:
    with pytest.raises(AppError) as exc:
        discounts.evaluate_discount(db, code=code, user_id=user_id, lines=lines, now=NOW)
    assert exc.value.field == "code"
    assert exc.value.status == 400
    return exc.value.code


# ---------------------------------------------------------------- evaluate_discount


def test_evaluate_returns_allocation_and_canonical_code(db: Session) -> None:
    p1, _ = make_product(db)
    p2, _ = make_product(db)
    discount_id = make_discount(db, code="Save10", kind="amount", amount_off_cents=100)
    result = discounts.evaluate_discount(
        db, code="  save10 ", user_id=None, lines=[pl(p1, 1000), pl(p2, 1000), pl(p2, 1000)], now=NOW
    )
    assert result.discount_id == discount_id
    assert result.code == "Save10"  # as stored; lookups are case-insensitive (citext)
    assert result.line_discounts == [34, 33, 33]
    assert result.total_cents == 100


@pytest.mark.parametrize("code", ["", "   ", "NOPE", "x" * 65])
def test_unknown_code(db: Session, code: str) -> None:
    assert error_code(db, code, [pl(1, 1000)]) == "discount_not_found"


def test_each_ineligibility_has_its_own_code(db: Session) -> None:
    p1, _ = make_product(db)
    p2, _ = make_product(db)
    lines = [pl(p1, 1000)]
    make_discount(db, code="OFF", active=False)
    make_discount(db, code="SOON", starts_at=NOW + timedelta(hours=1))
    make_discount(db, code="OLD", ends_at=NOW - timedelta(seconds=1))
    make_discount(db, code="MIN", min_subtotal_cents=1001)
    make_discount(db, code="OTHER", product_ids=[p2])
    make_discount(db, code="GONE", max_redemptions=2, redemption_count=2)
    assert error_code(db, "OFF", lines) == "discount_inactive"
    assert error_code(db, "SOON", lines) == "discount_not_started"
    assert error_code(db, "OLD", lines) == "discount_expired"
    assert error_code(db, "MIN", lines) == "discount_minimum_not_met"
    assert error_code(db, "OTHER", lines) == "discount_not_applicable"
    assert error_code(db, "GONE", lines) == "discount_limit_reached"


def test_product_scope_from_discount_products(db: Session) -> None:
    p1, _ = make_product(db)
    p2, _ = make_product(db)
    make_discount(db, code="HALF", percent_off=50, product_ids=[p2])
    result = discounts.evaluate_discount(db, code="HALF", user_id=None, lines=[pl(p1, 1000), pl(p2, 999)], now=NOW)
    assert result.line_discounts == [0, 500]  # 499.5 rounds half-up


def test_minimum_uses_only_eligible_lines(db: Session) -> None:
    p1, _ = make_product(db)
    p2, _ = make_product(db)
    make_discount(db, code="SCOPED", min_subtotal_cents=2000, product_ids=[p1])
    assert error_code(db, "SCOPED", [pl(p1, 1500), pl(p2, 5000)]) == "discount_minimum_not_met"


def test_per_customer_limit_counts_that_users_redemptions(db: Session) -> None:
    p1, _ = make_product(db)
    buyer, other = make_user(db), make_user(db)
    discount_id = make_discount(db, code="ONCE", per_customer_limit=1)
    assert discounts.record_redemption(
        db, discount_id=discount_id, user_id=buyer, order_id=make_order(db, buyer, discount_id=discount_id)
    )
    assert error_code(db, "ONCE", [pl(p1, 1000)], user_id=buyer) == "discount_customer_limit_reached"
    discounts.evaluate_discount(db, code="ONCE", user_id=other, lines=[pl(p1, 1000)], now=NOW)
    # A guest cart can't be counted per customer: checked again at checkout, when logged in.
    discounts.evaluate_discount(db, code="ONCE", user_id=None, lines=[pl(p1, 1000)], now=NOW)


# ---------------------------------------------------------------- record_redemption


def test_record_redemption_counts_once_per_order(db: Session) -> None:
    buyer = make_user(db)
    discount_id = make_discount(db, max_redemptions=5)
    order_id = make_order(db, buyer, discount_id=discount_id)
    assert discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=order_id)
    assert discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=order_id)
    assert discount_row(db, discount_id).redemption_count == 1
    rows = db.execute(
        text("SELECT user_id, order_id FROM discount_redemptions WHERE discount_id = :d"), {"d": discount_id}
    )
    assert rows.all() == [(buyer, order_id)]


def test_record_redemption_unlimited(db: Session) -> None:
    buyer = make_user(db)
    discount_id = make_discount(db)
    for _ in range(3):
        order_id = make_order(db, buyer, discount_id=discount_id)
        assert discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=order_id)
    assert discount_row(db, discount_id).redemption_count == 3


def test_record_redemption_over_the_cap_returns_false_and_audits(db: Session) -> None:
    buyer = make_user(db)
    discount_id = make_discount(db, max_redemptions=1)
    first = make_order(db, buyer, discount_id=discount_id)
    second = make_order(db, buyer, discount_id=discount_id)
    assert discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=first)
    assert not discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=second)
    assert discount_row(db, discount_id).redemption_count == 1
    orders = db.execute(text("SELECT order_id FROM discount_redemptions WHERE discount_id = :d"), {"d": discount_id})
    assert orders.scalars().all() == [first]
    (note,) = audit_rows(db, "discount.cap_reached")
    assert note.entity_type == "order" and note.entity_id == second
    assert note.after["discount_id"] == discount_id


def test_per_customer_limit_is_rechecked_when_a_second_pending_order_is_paid(db: Session) -> None:
    """Both orders passed evaluate_discount at checkout (nothing redeemed yet), then both get
    paid: only the first counts against a once-per-customer code, the second stays paid."""
    buyer, other = make_user(db), make_user(db)
    discount_id = make_discount(db, code="ONCEONLY", per_customer_limit=1)
    first = make_order(db, buyer, discount_id=discount_id)
    second = make_order(db, buyer, discount_id=discount_id)
    assert discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=first)
    assert not discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=second)
    # A replay of the first order is still idempotent, and other customers are unaffected.
    assert discounts.record_redemption(db, discount_id=discount_id, user_id=buyer, order_id=first)
    assert discounts.record_redemption(
        db, discount_id=discount_id, user_id=other, order_id=make_order(db, other, discount_id=discount_id)
    )
    assert discount_row(db, discount_id).redemption_count == 2
    rows = db.execute(
        text("SELECT user_id, order_id FROM discount_redemptions WHERE discount_id = :d ORDER BY id"),
        {"d": discount_id},
    ).all()
    assert [(r.user_id, r.order_id) for r in rows if r.user_id == buyer] == [(buyer, first)]
    (note,) = audit_rows(db, "discount.customer_limit_reached")
    assert note.entity_type == "order" and note.entity_id == second
    assert note.after["discount_id"] == discount_id and note.after["user_id"] == buyer
    assert audit_rows(db, "discount.cap_reached") == []


def test_per_customer_limit_above_one_allows_that_many(db: Session) -> None:
    buyer = make_user(db)
    discount_id = make_discount(db, per_customer_limit=2, max_redemptions=10)
    results = [
        discounts.record_redemption(
            db, discount_id=discount_id, user_id=buyer, order_id=make_order(db, buyer, discount_id=discount_id)
        )
        for _ in range(3)
    ]
    assert results == [True, True, False]
    assert discount_row(db, discount_id).redemption_count == 2


def test_redemption_timestamps_are_the_orders_paid_at_from_the_clock(db: Session) -> None:
    """mark_order_paid's `now` (the Clock) dates the redemption row and the discount's
    updated_at, not the database's transaction time."""
    buyer = make_user(db)
    _, price = make_product(db)
    discount_id = make_discount(db, max_redemptions=10)
    order_id = make_order(db, buyer, discount_id=discount_id)
    db.execute(
        text(
            "INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind, unit_amount_cents,"
            " quantity, line_total_cents) SELECT :o, product_id, id, 'X', 'one_time', 1000, 1, 1000"
            " FROM prices WHERE id = :p"
        ),
        {"o": order_id, "p": price},
    )
    frozen = NOW - timedelta(days=400)  # far from the transaction's now()
    order = orders_repo.lock(db, order_id)
    assert order is not None
    assert fulfilment.mark_order_paid(db, order, now=frozen, payment_id=None)
    created = db.execute(
        text("SELECT created_at FROM discount_redemptions WHERE order_id = :o"), {"o": order_id}
    ).scalar_one()
    assert created == frozen
    assert discount_row(db, discount_id).updated_at == frozen
    assert order.paid_at is None and (orders_repo.get(db, order_id) or order).paid_at == frozen


# ---------------------------------------------------------------- through checkout


def test_checkout_with_a_discount_records_the_redemption_once(client: TestClient, db: Session) -> None:
    fake = make_fake()
    with provider_override(client, fake) as shop:
        buyer = make_user(db)
        login(shop, db, buyer)
        p1, price1 = make_product(db, amount_cents=1000)
        _, price2 = make_product(db, amount_cents=2000)
        discount_id = make_discount(db, code="WELCOME", kind="amount", amount_off_cents=1000, max_redemptions=10)
        add_to_cart(shop, price1)
        add_to_cart(shop, price2)
        res = shop.post("/api/v1/cart/discount", json={"code": "welcome"})
        assert res.status_code == 200, res.text
        cart = res.json()
        assert cart["discount_cents"] == 1000 and cart["total_cents"] == 2000

        number = checkout(shop)["order_number"]
        order = order_row(db, number)
        assert (order.discount_id, order.discount_cents, order.total_cents) == (discount_id, 1000, 2000)
        items = db.execute(
            text("SELECT product_id, discount_cents FROM order_items WHERE order_id = :o ORDER BY id"), {"o": order.id}
        ).all()
        assert sum(i.discount_cents for i in items) == 1000
        assert dict((i.product_id, i.discount_cents) for i in items)[p1] == 333
        assert discount_row(db, discount_id).redemption_count == 0  # counted when paid

        obj = intent_object(db, number)
        send_webhook(shop, fake, "payment_intent.succeeded", obj, event_id="evt_disc_1")
        send_webhook(shop, fake, "payment_intent.succeeded", obj, event_id="evt_disc_2")  # a second delivery
        run_jobs(db, kinds={"process_webhook"})
        assert order_row(db, number).status == "paid"
        assert discount_row(db, discount_id).redemption_count == 1
        count = db.execute(text("SELECT count(*) FROM discount_redemptions WHERE order_id = :o"), {"o": order.id})
        assert count.scalar_one() == 1


def test_cart_shows_specific_discount_error(client: TestClient, db: Session) -> None:
    login(client, db, make_user(db))
    _, price = make_product(db, amount_cents=1000)
    make_discount(db, code="BIGSPEND", min_subtotal_cents=5000)
    add_to_cart(client, price)
    res = client.post("/api/v1/cart/discount", json={"code": "BIGSPEND"})
    assert res.status_code == 400
    assert res.json()["error"] == {
        "code": "discount_minimum_not_met",
        "message": "Your cart doesn't reach the minimum for that discount code",
        "field": "code",
    }
