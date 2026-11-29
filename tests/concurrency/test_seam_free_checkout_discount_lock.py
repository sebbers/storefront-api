"""Seam commerce2 <-> promotions: a $0 checkout inserts the order (orders.discount_id is a
foreign key, so the insert takes FOR KEY SHARE on the discount row) and then, in the same
transaction, mark_order_paid calls discounts.record_redemption, which locks that discount row.
Two customers checking out free with the same 100% code at the same moment must both succeed:
the redemption lock has to be compatible with KEY SHARE (FOR NO KEY UPDATE), otherwise both
transactions hold KEY SHARE, both wait to upgrade, and Postgres aborts one with a deadlock."""

import threading

from sqlalchemy import text

from app.db import new_session
from app.services import discounts
from tests.factories import make_user
from tests.factories.promotions import make_discount, make_order


def test_two_free_checkouts_with_one_code_at_once_do_not_deadlock(committed_db: None) -> None:
    with new_session() as s:
        discount_id = make_discount(s, code="FREEFORALL", max_redemptions=10)
        buyers = [make_user(s) for _ in range(2)]
        s.commit()

    barrier = threading.Barrier(2, timeout=10)
    results: list[object] = []
    errors: list[BaseException] = []

    def checkout(user_id: int) -> None:
        try:
            with new_session() as s:
                s.execute(text("SET LOCAL lock_timeout = '10s'"))
                order_id = make_order(s, user_id, discount_id=discount_id, total_cents=0)  # KEY SHARE
                barrier.wait()  # both orders inserted, both hold KEY SHARE on the discount
                results.append(
                    discounts.record_redemption(s, discount_id=discount_id, user_id=user_id, order_id=order_id)
                )
                s.commit()
        except BaseException as exc:  # collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=checkout, args=(b,)) for b in buyers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert errors == []
    assert results == [True, True]
    with new_session() as s:
        assert s.execute(text("SELECT redemption_count FROM discounts")).scalar_one() == 2
