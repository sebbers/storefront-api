"""Two users racing for one redeem code: exactly one wins, the other gets
code_already_redeemed, and there is one redemption order. First with the claim transaction
held open until the loser is blocked on the code's row lock (proven overlap), then through the
whole idempotent redeem flow started at the same moment from two threads."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.sessions import CurrentUser
from app.db import new_session
from app.errors import AppError
from app.services import redemptions
from tests.factories import make_product, make_user
from tests.factories.commerce import add_keys
from tests.factories.promotions import idem_key, make_redeem_code, race, subscription_subscriber


def setup(n_users: int) -> tuple[str, list[CurrentUser]]:
    with new_session() as s:
        product, price = make_product(s, license=True)
        add_keys(s, product, 5)
        code = make_redeem_code(s, price)
        users = [
            CurrentUser(u, f"u{u}@example.com", "Racer", "customer", True, 0)
            for u in (make_user(s) for _ in range(n_users))
        ]
        s.commit()
    return code, users


def check_one_winner(code: str, users: list[CurrentUser]) -> int:
    with new_session() as s:
        row = s.execute(text("SELECT * FROM redeem_codes WHERE code = :c"), {"c": code}).one()
        assert row.redeemed_by in {u.id for u in users}
        orders = s.execute(text("SELECT id, user_id, status FROM orders WHERE kind = 'redemption'")).all()
        assert [(o.id, o.user_id, o.status) for o in orders] == [(row.order_id, row.redeemed_by, "paid")]
        keys = s.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one()
        assert keys == 1
        return int(row.redeemed_by)


def test_redeem_two_users_race_for_one_code_overlapping_transactions(committed_db: None) -> None:
    code, users = setup(2)
    now = datetime.now(UTC)

    def claim(user: CurrentUser) -> Callable[[Session], object]:
        return lambda s: redemptions._redeem(s, user, code, now=now)

    results, errors = race([claim(u) for u in users])
    assert len(results) == 1 and len(errors) == 1
    assert isinstance(errors[0], AppError) and errors[0].code == "code_already_redeemed"
    check_one_winner(code, users)


def test_redeem_many_users_race_through_the_full_flow(committed_db: None) -> None:
    code, users = setup(6)
    start = threading.Barrier(len(users), timeout=30)
    outcomes: dict[int, object] = {}

    def worker(user: CurrentUser) -> None:
        with new_session() as s:
            start.wait()
            try:
                outcomes[user.id] = redemptions.redeem(
                    s, user, code=code, idempotency_key=idem_key(), now=datetime.now(UTC)
                ).status_code
            except AppError as exc:
                outcomes[user.id] = exc.code

    threads = [threading.Thread(target=worker, args=(u,)) for u in users]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert sorted(map(str, outcomes.values())) == ["201"] + ["code_already_redeemed"] * 5
    winner = check_one_winner(code, users)
    assert outcomes[winner] == 201
    with new_session() as s:
        # Losers' idempotency keys were released (nothing was committed for them).
        keys = s.execute(text("SELECT user_id, status FROM idempotency_keys")).all()
        assert [(k.user_id, k.status) for k in keys] == [(winner, "completed")]


def test_redeem_two_codes_for_one_subscription_product_at_once(committed_db: None) -> None:
    """One customer redeems two codes for the same recurring product at the same moment. With
    a subscriber starting the subscription on order.paid, exactly one redemption succeeds; the
    other gets 409 already_subscribed (not a 500 from subscriptions_one_live) and its code stays
    unused."""
    with new_session() as s:
        product, price = make_product(s, kind="recurring", interval="month")
        codes = [make_redeem_code(s, price) for _ in range(2)]
        uid = make_user(s)
        s.commit()
    user = CurrentUser(uid, f"u{uid}@example.com", "Subscriber", "customer", True, 0)
    now = datetime.now(UTC)

    def claim(code: str) -> Callable[[Session], object]:
        return lambda s: redemptions._redeem(s, user, code, now=now)

    with subscription_subscriber():
        results, errors = race([claim(c) for c in codes])
    assert len(results) == 1 and len(errors) == 1, errors
    assert isinstance(errors[0], AppError) and errors[0].code == "already_subscribed"
    with new_session() as s:
        live = s.execute(
            text("SELECT count(*) FROM subscriptions WHERE user_id = :u AND product_id = :p"), {"u": uid, "p": product}
        ).scalar_one()
        assert live == 1
        rows = s.execute(text("SELECT code, redeemed_by, order_id FROM redeem_codes ORDER BY id")).all()
        assert sorted(r.redeemed_by is None for r in rows) == [False, True]
        assert all((r.redeemed_by is None) == (r.order_id is None) for r in rows)
        assert s.execute(text("SELECT count(*) FROM orders")).scalar_one() == 1
