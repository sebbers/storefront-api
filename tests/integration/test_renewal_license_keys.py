"""A renewal extends the license the customer already holds: it must never take new keys from
the pool, send fresh keys, or raise a shortage alert.

fulfilment decides from orders_repo.items(). On this branch that reads delivers_license_key
from the live product, not the order_items snapshot (false for renewal items), so the test is
an expected failure until the commerce2 change that reads the snapshot (or skips keys for
renewal orders) is merged; once it is, the condition is false and the test runs normally."""

import inspect
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.repositories import orders as orders_repo
from app.services import fulfilment, renewals
from tests.factories.subscriptions import (
    T0,
    add_card,
    fake_provider,
    jobs_of,
    make_recurring,
    make_subscription,
    make_user,
    renewal_orders,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)

_RENEWALS_GET_NO_KEYS = "oi.delivers_license_key" in inspect.getsource(orders_repo.items) or "DELIVERS_KEYS" in (
    inspect.getsource(fulfilment)
)


@pytest.mark.xfail(
    not _RENEWALS_GET_NO_KEYS,
    reason="needs commerce2: orders_repo.items() must read the order_items snapshot columns",
    strict=True,
)
def test_renewal_of_a_license_key_product_assigns_no_keys(db: Session) -> None:
    user = make_user(db)
    card = add_card(db, user)
    product, price = make_recurring(db, amount_cents=1000, license=True)
    for n in range(3):
        db.execute(
            text("INSERT INTO license_keys (product_id, key) VALUES (:p, :k)"), {"p": product, "k": f"K-{product}-{n}"}
        )
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=card, quantity=2)

    assert renewals.renew_subscription(db, fake_provider(), sid, now=FEB_28) == "renewed"
    (order,) = renewal_orders(db, sid)
    assigned = db.execute(
        text(
            "SELECT count(*) FROM license_keys k JOIN order_items oi ON oi.id = k.order_item_id WHERE oi.order_id = :o"
        ),
        {"o": order.id},
    ).scalar_one()
    assert assigned == 0
    free = db.execute(
        text("SELECT count(*) FROM license_keys WHERE product_id = :p AND order_item_id IS NULL"), {"p": product}
    ).scalar_one()
    assert free == 3
    assert jobs_of(db, "license_key_shortage") == []
