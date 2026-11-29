"""C2 under a real race: two POST /checkout requests with the same Idempotency-Key at the same
moment, each in its own connection and transaction (threading.Barrier). Exactly one does the
work; the other gets 409 request_in_progress or, if it arrives after the first finished, a
replay. One order, one PaymentIntent."""

import threading
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from app.auth.sessions import CurrentUser
from app.db import new_session
from app.errors import AppError
from app.payments.fake import FakeProvider
from app.payments.provider import PaymentIntent
from app.repositories import carts as carts_repo
from app.schemas.common import Address
from app.services import checkout as checkout_service
from tests.factories import make_product, make_user
from tests.factories.commerce import make_fake


class HoldingProvider(FakeProvider):
    """Holds the first PaymentIntent call open until `release` is set, so the first request is
    still in progress while the second runs."""

    release: threading.Event
    hold: bool

    def create_payment_intent(self, **kwargs: Any) -> PaymentIntent:
        if self.hold:
            self.release.wait(10)
        return super().create_payment_intent(**kwargs)


def buyer_with_cart() -> CurrentUser:
    with new_session() as s:
        _, price = make_product(s, amount_cents=2500)
        user_id = make_user(s)
        cart = carts_repo.get_or_create_user_cart(s, user_id)
        carts_repo.add_item(s, cart.id, price, 1)
        s.commit()
    return CurrentUser(user_id, f"u{user_id}@example.com", "Buyer", "customer", True, 0)


def race(fake: FakeProvider, user: CurrentUser, on_done: Any = None) -> list[tuple[int, str]]:
    """Both requests start together. Returns (status, code-or-order-number) per request."""
    start = threading.Barrier(2, timeout=30)
    results: list[tuple[int, str]] = []
    lock = threading.Lock()

    def request() -> None:
        with new_session() as s:
            start.wait()
            try:
                r = checkout_service.create_checkout(
                    s, fake, user, idempotency_key="c2-race-key-0001", address=Address(), now=datetime.now(UTC)
                )
                outcome = (r.status_code, "replay" if r.replayed else str(r.body["order_number"]))
            except AppError as exc:
                outcome = (exc.status, exc.code)
        with lock:
            results.append(outcome)
        if on_done is not None:
            on_done(outcome)

    threads = [threading.Thread(target=request) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results


def totals() -> tuple[int, int, int]:
    with new_session() as s:
        return (
            s.execute(text("SELECT count(*) FROM orders")).scalar_one(),
            s.execute(text("SELECT count(*) FROM payments")).scalar_one(),
            s.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one(),
        )


def test_c2_concurrent_same_key_one_runs_the_other_conflicts(committed_db: None) -> None:
    fake = HoldingProvider(webhook_secret=make_fake().webhook_secret)
    fake.release, fake.hold = threading.Event(), True
    user = buyer_with_cart()

    def release_when_rejected(outcome: tuple[int, str]) -> None:
        if outcome[0] != 201:
            fake.release.set()  # the loser has answered: let the winner finish

    results = race(fake, user, on_done=release_when_rejected)
    fake.release.set()
    assert sorted(code for code, _ in results) == [201, 409], results
    assert (409, "request_in_progress") in results
    assert fake.count("payment_intent") == 1
    assert totals() == (1, 1, 1)


def test_c2_concurrent_same_key_never_double_charges(committed_db: None) -> None:
    """No holding: whichever interleaving happens, the outcome is one order and one intent,
    and the second answer is a 409 or a replay of the first."""
    fake = make_fake()  # one provider: its object ids are only unique within an instance
    for attempt in range(1, 6):
        user = buyer_with_cart()
        results = race(fake, user)
        winners = [r for r in results if r[0] == 201 and r[1] != "replay"]
        others = [r for r in results if r not in winners]
        assert len(winners) == 1, results
        assert others in ([(409, "request_in_progress")], [(201, "replay")]), results
        assert fake.count("payment_intent") == attempt
        with new_session() as s:
            assert s.execute(text("SELECT count(*) FROM orders WHERE user_id = :u"), {"u": user.id}).scalar_one() == 1
