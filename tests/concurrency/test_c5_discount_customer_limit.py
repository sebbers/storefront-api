"""C5 for the per-customer limit: one customer's two orders for a once-per-customer code
(both placed while unused, so checkout validated each) are paid at the same moment in two real
transactions. Exactly one counts; the other order stays paid with an audit note. The winner
commits only once the loser is blocked on the discount's row lock, so the overlap is real."""

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import new_session
from app.repositories import orders as orders_repo
from app.services import discounts, fulfilment
from tests.factories import make_product, make_user
from tests.factories.promotions import make_discount, make_order, race


def test_c5_one_customer_two_orders_paid_at_once_redeemed_once(committed_db: None) -> None:
    with new_session() as s:
        _, price = make_product(s)
        discount_id = make_discount(s, code="ONCEEACH", per_customer_limit=1)  # no global cap
        buyer = make_user(s)
        orders = [make_order(s, buyer, discount_id=discount_id) for _ in range(2)]
        for order_id in orders:
            s.execute(
                text(
                    "INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,"
                    " unit_amount_cents, quantity, line_total_cents)"
                    " SELECT :o, product_id, id, 'X', 'one_time', 1000, 1, 1000 FROM prices WHERE id = :p"
                ),
                {"o": order_id, "p": price},
            )
        s.commit()

    def pay(order_id: int) -> Callable[[Session], object]:
        def run(s: Session) -> object:
            order = orders_repo.lock(s, order_id)
            assert order is not None
            return fulfilment.mark_order_paid(s, order, now=datetime.now(UTC), payment_id=None)

        return run

    results, errors = race([pay(o) for o in orders])
    assert errors == [] and results == [True, True]

    with new_session() as s:
        statuses = s.execute(text("SELECT status FROM orders ORDER BY id")).scalars().all()
        assert statuses == ["paid", "paid"]  # never fail a paid order
        assert s.execute(text("SELECT redemption_count FROM discounts")).scalar_one() == 1
        redeemed = s.execute(text("SELECT order_id FROM discount_redemptions")).scalars().all()
        assert len(redeemed) == 1 and redeemed[0] in orders
        loser = orders[1] if redeemed[0] == orders[0] else orders[0]
        notes = (
            s.execute(text("SELECT entity_id FROM audit_log WHERE action = 'discount.customer_limit_reached'"))
            .scalars()
            .all()
        )
        assert notes == [loser]


def test_c5_customer_limit_holds_under_many_parallel_redemptions(committed_db: None) -> None:
    with new_session() as s:
        discount_id = make_discount(s, per_customer_limit=2, max_redemptions=100)
        buyer = make_user(s)
        orders = [make_order(s, buyer, discount_id=discount_id) for _ in range(6)]
        s.commit()

    def redeem(order_id: int) -> Callable[[Session], object]:
        return lambda s: discounts.record_redemption(s, discount_id=discount_id, user_id=buyer, order_id=order_id)

    results, errors = race([redeem(o) for o in orders])
    assert errors == []
    assert sorted(results, key=bool) == [False] * 4 + [True] * 2  # type: ignore[arg-type]
    with new_session() as s:
        assert s.execute(text("SELECT redemption_count FROM discounts")).scalar_one() == 2
        assert s.execute(text("SELECT count(*) FROM discount_redemptions")).scalar_one() == 2
