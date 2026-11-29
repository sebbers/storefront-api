"""Stage 2 integration seams, end to end across tracks that were built in parallel against
each other's documented signatures:

- commerce2 -> ledger: refund.succeeded (admin API and provider dashboard refunds) is posted.
- commerce2 -> subscriptions: a free-trial checkout collects the card with a SetupIntent, and
  setup_intent.succeeded starts a trialing subscription on the card just entered.
- subscriptions -> commerce2 -> ledger: a renewal is paid through mark_order_paid, assigns no
  license keys, and its payment is posted as subscription revenue.
- usage -> commerce2 -> ledger: a usage invoice is paid through mark_order_paid and posted as
  usage revenue.
"""

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.handlers import payments as payment_handlers
from app.payments.fake import FakeProvider
from app.services import invoicing, ledger, renewals
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_keys,
    add_to_cart,
    charge_refunded,
    checkout,
    make_fake,
    order_row,
    paid_order,
    provider_override,
    refund_object,
    run_jobs,
    send_webhook,
)
from tests.factories.ledger import check_balances_now, entries
from tests.factories.usage import STANDARD_TIERS, add_event, invoices_of, make_meter
from tests.factories.usage import add_card as add_usage_card


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    f = make_fake()
    monkeypatch.setattr(payment_handlers, "get_provider", lambda: f)
    return f


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


def _balanced(posting: dict[str, int]) -> bool:
    return bool(posting) and sum(posting.values()) == 0


# --- commerce2 -> ledger -----------------------------------------------------------------


def test_admin_refund_is_posted_to_the_ledger(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    payment_id = db.execute(text("SELECT id FROM payments WHERE order_id = :o"), {"o": order.id}).scalar_one()
    sale = entries(db, "payment", payment_id)
    assert _balanced(sale) and sale[ledger.REVENUE_CHECKOUT] != 0

    login(shop, db, make_user(db, role="admin", email="seam-admin@example.com"))
    res = shop.post(
        f"/api/v1/admin/orders/{order.id}/refunds",
        json={"amount_cents": 1200},
        headers={"Idempotency-Key": "seam-refund-1"},
    )
    assert res.status_code == 201, res.text
    posting = entries(db, "refund", res.json()["id"])
    assert _balanced(posting)
    assert abs(posting[ledger.REFUNDS]) == 1200 and abs(posting["cash:fake"]) == 1200
    check_balances_now(db)


def test_refund_made_in_the_provider_dashboard_is_posted(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    order = paid_order(shop, db, fake, amount_cents=4000)
    obj = charge_refunded(db, order.id, refund_object(db, order.id, refund_id="re_dashboard", amount=4000))
    assert send_webhook(shop, fake, "charge.refunded", obj).status_code == 200
    run_jobs(db, kinds={"process_webhook"})
    refund_id = db.execute(text("SELECT id FROM refunds WHERE provider_refund_id = 're_dashboard'")).scalar_one()
    posting = entries(db, "refund", refund_id)
    assert _balanced(posting) and abs(posting["cash:fake"]) == 4000
    assert order_row(db, order.number).status == "refunded"


# --- commerce2 -> subscriptions ------------------------------------------------------------


def test_free_trial_checkout_starts_a_trialing_subscription_on_the_card_entered(
    shop: TestClient, db: Session, fake: FakeProvider
) -> None:
    buyer = make_user(db, email="seam-trial@example.com")
    login(shop, db, buyer)
    db.execute(  # an older default card: the subscription must not use it
        text(
            "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4, is_default)"
            " VALUES (:u, 'fake', 'pm_old_default', 'visa', '1111', true)"
        ),
        {"u": buyer},
    )
    product, price = make_product(
        db, name="Pro plan", amount_cents=1500, kind="recurring", interval="month", trial_days=14
    )
    add_to_cart(shop, price)
    body = checkout(shop)
    assert body["mode"] == "setup" and body["total_cents"] == 0
    order = order_row(db, body["order_number"])
    customer = db.execute(text("SELECT stripe_customer_id FROM users WHERE id = :u"), {"u": buyer}).scalar()
    seti: dict[str, Any] = {
        "id": "seti_seam",
        "object": "setup_intent",
        "status": "succeeded",
        "payment_method": "pm_card_visa",
        "customer": customer,
        "metadata": {"order_id": str(order.id), "idempotency_key": f"order:{order.id}:seti"},
    }
    assert send_webhook(shop, fake, "setup_intent.succeeded", seti).status_code == 200
    run_jobs(db, kinds={"process_webhook"})

    assert order_row(db, body["order_number"]).status == "paid"
    sub = db.execute(
        text(
            "SELECT s.status, pm.provider_payment_method_id AS pm FROM subscriptions s"
            " JOIN payment_methods pm ON pm.id = s.payment_method_id WHERE s.user_id = :u AND s.product_id = :p"
        ),
        {"u": buyer, "p": product},
    ).one()
    assert (sub.status, sub.pm) == ("trialing", "pm_card_visa")
    assert not any(c[0] == "charge_off_session" for c in fake.calls)
    assert db.execute(text("SELECT count(*) FROM payments WHERE order_id = :o"), {"o": order.id}).scalar_one() == 0


# --- subscriptions -> fulfilment -> ledger ---------------------------------------------------


def test_renewal_of_a_license_product_assigns_no_keys_and_posts_subscription_revenue(
    db: Session, fake: FakeProvider
) -> None:
    from tests.factories.subscriptions import T0, add_card, make_recurring, make_subscription, renewal_orders
    from tests.factories.subscriptions import make_user as make_subscriber
    from tests.factories.subscriptions import paid_order as paid_subscription_order

    user = make_subscriber(db)
    card = add_card(db, user)
    product, price = make_recurring(db, amount_cents=1000, name="Keyed Pro")
    db.execute(text("UPDATE products SET delivers_license_key = true WHERE id = :p"), {"p": product})
    add_keys(db, product, 3)
    paid_subscription_order(db, user, [(make_recurring(db)[1], 1)], paid_at=T0 - timedelta(days=40))
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=card)
    end = db.execute(text("SELECT current_period_end FROM subscriptions WHERE id = :s"), {"s": sid}).scalar_one()

    assert renewals.renew_subscription(db, fake, sid, now=end + timedelta(minutes=1)) == "renewed"
    (order,) = renewal_orders(db, sid)
    assert order.status == "paid"
    assigned = db.execute(
        text("SELECT count(*) FROM license_keys k JOIN order_items i ON i.id = k.order_item_id WHERE i.order_id = :o"),
        {"o": order.id},
    ).scalar_one()
    assert assigned == 0
    payment_id = db.execute(text("SELECT id FROM payments WHERE order_id = :o"), {"o": order.id}).scalar_one()
    posting = entries(db, "payment", payment_id)
    assert _balanced(posting) and posting[ledger.REVENUE_SUBSCRIPTIONS] != 0


# --- usage -> fulfilment -> ledger -----------------------------------------------------------


def test_paid_usage_invoice_posts_usage_revenue(db: Session, fake: FakeProvider) -> None:
    from datetime import UTC, datetime

    from app.domain.tiers import Period

    user = make_user(db, email="seam-metered@example.com")
    meter = make_meter(db, key="seam.calls", name="Calls", unit="call", tiers=STANDARD_TIERS, product_name="Seam API")
    add_usage_card(db, user)
    add_event(db, user, meter, 5000, datetime(2026, 10, 10, 12, tzinfo=UTC))
    summary = invoicing.run(db, fake, period=Period(2026, 10), now=datetime(2026, 11, 1, 1, tzinfo=UTC))
    assert summary.charged == 1
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "paid"
    payment_id = db.execute(text("SELECT id FROM payments WHERE order_id = :o"), {"o": invoice.order_id}).scalar_one()
    posting = entries(db, "payment", payment_id)
    assert _balanced(posting) and posting[ledger.REVENUE_USAGE] != 0
