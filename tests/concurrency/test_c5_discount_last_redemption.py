"""C5: a discount with one redemption left, used by two orders paid at the same moment, is
redeemed exactly once. Both orders were placed while the slot was free (checkout validated the
code for each), then their payments are processed in two real transactions that start together
(threading.Barrier) and only commit once both have done their work. Both orders end paid."""

import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from app.auth.sessions import CurrentUser
from app.db import get_engine, new_session
from app.payments.provider import WebhookEvent
from app.repositories import carts as carts_repo
from app.repositories import orders as orders_repo
from app.schemas.common import Address
from app.services import checkout as checkout_service
from app.services import discounts, fulfilment, webhooks
from tests.factories import make_product, make_user
from tests.factories.commerce import make_fake, new_key
from tests.factories.promotions import make_discount, make_order


def _blocked_sessions(conn: Connection) -> int:
    return int(
        conn.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            )
        ).scalar_one()
    )


def race(work: list[Callable[[Session], object]]) -> tuple[list[object], list[BaseException]]:
    """Run each function in its own thread and transaction, all starting together. A worker
    commits only once every other worker has either finished its work too or is blocked on a
    row lock (seen in pg_stat_activity), so the transactions provably overlap: the losers are
    waiting on the winner's lock, not running after it. (A plain "everyone finished" barrier
    would deadlock here, since the losers can't finish while the winner holds the lock.)"""
    n = len(work)
    start = threading.Barrier(n, timeout=30)
    done = [0]
    guard = threading.Lock()
    results: list[object] = []
    errors: list[BaseException] = []

    def wait_for_overlap() -> None:
        deadline = time.monotonic() + 30
        with get_engine().connect() as conn:
            while time.monotonic() < deadline:
                with guard:
                    pending = n - done[0]
                if pending == 0 or _blocked_sessions(conn) >= pending:
                    return
                conn.rollback()
                time.sleep(0.01)
        raise TimeoutError("the other transactions neither finished nor blocked")

    def worker(fn: Callable[[Session], object]) -> None:
        try:
            with new_session() as s:
                start.wait()
                out = fn(s)
                with guard:
                    done[0] += 1
                wait_for_overlap()
                s.commit()
                results.append(out)
        except BaseException as exc:
            errors.append(exc)
            start.abort()

    threads = [threading.Thread(target=worker, args=(fn,)) for fn in work]
    for t in threads:
        t.start()
    for t in threads:
        t.join(90)
    return results, errors


def discounted_order(fake: object, *, price_id: int, code: str) -> tuple[int, int]:
    """A new user checks out a cart with `code` applied (through the real checkout service,
    committed). Returns (order_id, webhook_event_id of its payment_intent.succeeded)."""
    with new_session() as s:
        user_id = make_user(s)
        cart = carts_repo.get_or_create_user_cart(s, user_id)
        carts_repo.add_item(s, cart.id, price_id, 1)
        carts_repo.set_discount_code(s, cart.id, code)
        s.commit()
        user = CurrentUser(user_id, f"u{user_id}@example.com", "Buyer", "customer", True, 0)
        result = checkout_service.create_checkout(
            s,
            fake,  # type: ignore[arg-type]
            user,
            idempotency_key=new_key(),
            address=Address(),
            now=datetime.now(UTC),
        )
        order = s.execute(
            text(
                "SELECT o.id, o.discount_id, p.provider_payment_id, o.total_cents FROM orders o"
                " JOIN payments p ON p.order_id = o.id WHERE o.number = :n"
            ),
            {"n": result.body["order_number"]},
        ).one()
        assert order.discount_id is not None
        obj = {
            "id": order.provider_payment_id,
            "amount": int(order.total_cents),
            "metadata": {"order_id": str(order.id)},
        }
        event_id = f"evt_{uuid.uuid4().hex[:12]}"
        event = WebhookEvent(
            event_id,
            "payment_intent.succeeded",
            obj,
            {"id": event_id, "type": "payment_intent.succeeded", "data": {"object": obj}},
        )
        webhooks.receive(s, provider="stripe", event=event)
        stored = s.execute(text("SELECT id FROM webhook_events WHERE event_id = :e"), {"e": event_id}).scalar_one()
        s.commit()
        return int(order.id), int(stored)


def test_c5_last_redemption_two_orders_paid_at_once_redeemed_once(committed_db: None) -> None:
    fake = make_fake()
    with new_session() as s:
        _, price = make_product(s, amount_cents=4900)
        discount_id = make_discount(s, code="LASTONE", kind="amount", amount_off_cents=1000, max_redemptions=3)
        s.execute(text("UPDATE discounts SET redemption_count = 2 WHERE id = :d"), {"d": discount_id})
        s.commit()
    (order_a, event_a), (order_b, event_b) = (
        discounted_order(fake, price_id=price, code="LASTONE"),
        discounted_order(fake, price_id=price, code="LASTONE"),
    )

    def pay(event_id: int) -> Callable[[Session], object]:
        return lambda s: webhooks.process(s, event_id, payment_provider="fake", now=datetime.now(UTC))

    _, errors = race([pay(event_a), pay(event_b)])
    assert errors == []

    with new_session() as s:
        statuses = {r.id: r.status for r in s.execute(text("SELECT id, status FROM orders"))}
        assert statuses == {order_a: "paid", order_b: "paid"}  # never fail a paid order
        assert s.execute(text("SELECT redemption_count FROM discounts")).scalar_one() == 3
        redeemed = s.execute(text("SELECT order_id FROM discount_redemptions")).scalars().all()
        assert len(redeemed) == 1 and redeemed[0] in {order_a, order_b}
        loser = order_b if redeemed[0] == order_a else order_a
        notes = s.execute(text("SELECT entity_id FROM audit_log WHERE action = 'discount.cap_reached'")).scalars().all()
        assert notes == [loser]


def test_c5_many_concurrent_redemptions_never_exceed_the_cap(committed_db: None) -> None:
    with new_session() as s:
        discount_id = make_discount(s, max_redemptions=3)
        users = [make_user(s) for _ in range(8)]
        orders = [(u, make_order(s, u, discount_id=discount_id)) for u in users]
        s.commit()

    def redeem(user_id: int, order_id: int) -> Callable[[Session], object]:
        return lambda s: discounts.record_redemption(s, discount_id=discount_id, user_id=user_id, order_id=order_id)

    results, errors = race([redeem(u, o) for u, o in orders])
    assert errors == []
    assert sorted(results, key=bool) == [False] * 5 + [True] * 3  # type: ignore[arg-type]
    with new_session() as s:
        assert s.execute(text("SELECT redemption_count FROM discounts")).scalar_one() == 3
        assert s.execute(text("SELECT count(*) FROM discount_redemptions")).scalar_one() == 3


def test_c5_same_order_paid_twice_at_once_counts_once(committed_db: None) -> None:
    """A redelivered webhook racing the first: both lock the order, so only one marks it paid,
    and the redemption row's unique (discount_id, order_id) keeps the count at one."""
    with new_session() as s:
        discount_id = make_discount(s, max_redemptions=10)
        user = make_user(s)
        _, price = make_product(s)
        order_id = make_order(s, user, discount_id=discount_id)
        s.execute(
            text(
                "INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind, unit_amount_cents,"
                " quantity, line_total_cents) SELECT :o, product_id, id, 'X', 'one_time', 1000, 1, 1000"
                " FROM prices WHERE id = :p"
            ),
            {"o": order_id, "p": price},
        )
        s.commit()

    def pay(s: Session) -> object:
        order = orders_repo.lock(s, order_id)
        assert order is not None
        return fulfilment.mark_order_paid(s, order, now=datetime.now(UTC), payment_id=None)

    results, errors = race([pay, pay])
    assert errors == []
    assert sorted(results, key=bool) == [False, True]  # type: ignore[arg-type]
    with new_session() as s:
        assert s.execute(text("SELECT redemption_count FROM discounts")).scalar_one() == 1
        assert s.execute(text("SELECT count(*) FROM discount_redemptions")).scalar_one() == 1
