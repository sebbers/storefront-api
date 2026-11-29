"""C3: buyers racing for the last license keys. Each fulfilment runs in its own connection at
the same moment (threading.Barrier); every transaction claims its key before any commits."""

import threading
from datetime import UTC, datetime

from sqlalchemy import text

from app.db import new_session
from app.services import webhooks
from tests.factories import make_product
from tests.factories.commerce import add_keys, committed_order, make_fake


def race(event_ids: list[int]) -> list[BaseException]:
    """Process each event in its own thread and transaction. All start together, and none
    commits until all have finished their work, so the transactions truly overlap."""
    start = threading.Barrier(len(event_ids), timeout=30)
    before_commit = threading.Barrier(len(event_ids), timeout=30)
    errors: list[BaseException] = []

    def worker(event_id: int) -> None:
        try:
            with new_session() as s:
                start.wait()
                webhooks.process(s, event_id, payment_provider="fake", now=datetime.now(UTC))
                before_commit.wait()
                s.commit()
        except BaseException as exc:
            errors.append(exc)
            start.abort()
            before_commit.abort()

    threads = [threading.Thread(target=worker, args=(e,)) for e in event_ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return errors


def setup_pool(keys: int) -> tuple[int, int, list[str]]:
    with new_session() as s:
        product, price = make_product(s, license=True, amount_cents=4900)
        pool = add_keys(s, product, keys)
        s.commit()
    return product, price, pool


def test_c3_two_buyers_race_for_the_last_key(committed_db: None) -> None:
    fake = make_fake()
    _, price, (last_key,) = setup_pool(1)
    (order_a, event_a), (order_b, event_b) = (
        committed_order(fake, price_id=price),
        committed_order(fake, price_id=price),
    )

    assert race([event_a, event_b]) == []

    with new_session() as s:
        statuses = dict(s.execute(text("SELECT id, status FROM orders")).all())
        assert statuses == {order_a: "paid", order_b: "paid"}  # never fail a paid order
        assigned = s.execute(
            text("SELECT oi.order_id, lk.key FROM license_keys lk JOIN order_items oi ON oi.id = lk.order_item_id")
        ).all()
        assert len(assigned) == 1 and assigned[0].key == last_key
        winner = assigned[0].order_id
        loser = order_b if winner == order_a else order_a
        shortages = s.execute(text("SELECT payload FROM jobs WHERE kind = 'license_key_shortage'")).scalars().all()
        assert len(shortages) == 1 and shortages[0]["order_id"] == loser
        receipts = (
            s.execute(text("SELECT payload FROM jobs WHERE kind = 'send_email' AND payload->>'template' = 'receipt'"))
            .scalars()
            .all()
        )
        assert len(receipts) == 2


def test_c3_many_buyers_few_keys_no_key_assigned_twice(committed_db: None) -> None:
    fake = make_fake()
    _, price, pool = setup_pool(3)
    orders = [committed_order(fake, price_id=price) for _ in range(6)]

    assert race([event for _, event in orders]) == []

    with new_session() as s:
        assert s.execute(text("SELECT count(*) FROM orders WHERE status = 'paid'")).scalar_one() == 6
        rows = s.execute(text("SELECT key, order_item_id FROM license_keys WHERE order_item_id IS NOT NULL")).all()
        assert sorted(r.key for r in rows) == sorted(pool)
        assert len({r.order_item_id for r in rows}) == 3
        assert s.execute(text("SELECT count(*) FROM jobs WHERE kind = 'license_key_shortage'")).scalar_one() == 3


def test_c3_quantity_orders_racing_share_no_key(committed_db: None) -> None:
    """One item of quantity N takes N keys (license_keys.order_item_id is no longer UNIQUE).
    Two quantity-2 orders racing for a pool of 3: every key goes to exactly one item, the
    pool is used up, and exactly one key is reported missing."""
    fake = make_fake()
    _, price, pool = setup_pool(3)
    orders = [committed_order(fake, price_id=price, quantity=2) for _ in range(2)]

    assert race([event for _, event in orders]) == []

    with new_session() as s:
        items = s.execute(text("SELECT id, quantity FROM order_items")).all()
        assert sorted(i.quantity for i in items) == [2, 2]  # one item per line, not split
        rows = s.execute(text("SELECT key, order_item_id FROM license_keys WHERE order_item_id IS NOT NULL")).all()
        assert sorted(r.key for r in rows) == sorted(pool)
        assert len(rows) == len({r.key for r in rows}) == 3
        assert {r.order_item_id for r in rows} <= {i.id for i in items}
        shortages = s.execute(text("SELECT payload FROM jobs WHERE kind = 'license_key_shortage'")).scalars().all()
        assert sum(i["missing"] for p in shortages for i in p["items"]) == 1
