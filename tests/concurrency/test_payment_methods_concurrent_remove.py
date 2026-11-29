"""Two cards, a live subscription on one, and both removed at the same moment: one removal
wins, the other is refused with 409, and the subscription always ends on a card that is still
attached (before, both passed the check and the subscription was left on no card at all)."""

import threading
from typing import Any

import pytest
from sqlalchemy import text

from app.clock import FrozenClock
from app.db import new_session
from app.errors import AppError
from app.services import payment_methods
from tests.factories.subscriptions import T0, add_card, fake_provider, make_recurring, make_subscription, make_user


@pytest.mark.parametrize("attempt", range(3))
def test_removing_both_cards_at_once_never_strands_a_live_subscription(committed_db: None, attempt: int) -> None:
    with new_session() as s:
        user = make_user(s)
        a = add_card(s, user, "pm_card_visa")
        b = add_card(s, user, "pm_card_mastercard", default=False)
        _, price = make_recurring(s)
        sid = make_subscription(s, user, price, payment_method_id=a)
        s.commit()

    fake = fake_provider()
    now = FrozenClock(T0).now()
    barrier = threading.Barrier(2)
    outcomes: dict[int, Any] = {}

    def remove(card: int) -> None:
        with new_session() as s:
            barrier.wait(timeout=10)
            try:
                payment_methods.remove(s, fake, user, card, now=now)
                outcomes[card] = "removed"
            except AppError as exc:
                outcomes[card] = exc.code

    threads = [threading.Thread(target=remove, args=(c,)) for c in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert sorted(outcomes.values()) == ["payment_method_in_use", "removed"]
    with new_session() as s:
        card = s.execute(
            text(
                "SELECT pm.id, pm.detached_at FROM subscriptions su JOIN payment_methods pm"
                " ON pm.id = su.payment_method_id WHERE su.id = :id"
            ),
            {"id": sid},
        ).one()
        attached = s.execute(
            text("SELECT count(*) FROM payment_methods WHERE user_id = :u AND detached_at IS NULL"), {"u": user}
        ).scalar_one()
    assert card.detached_at is None and attached == 1
