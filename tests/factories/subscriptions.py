"""Subscription test helpers: recurring prices, saved cards, paid orders that start
subscriptions through the real order.paid path, subscriptions in any state, discounts, and
running queued jobs with a test clock and provider."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import count
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.sessions import SESSION_COOKIE, create_session
from app.clock import Clock, get_clock
from app.jobs import queue
from app.jobs.registry import get_handler
from app.payments import get_provider
from app.payments.fake import FakeProvider
from app.payments.provider import ChargeResult, ProviderError
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.services import fulfilment, webhooks

_seq = count(1)

# Far enough in the future that jobs enqueued with the database's now() are already due.
T0 = datetime(2031, 1, 31, 12, 0, tzinfo=UTC)
ADDRESS = {"line1": "1 Main St", "city": "Springfield", "region": "CA", "postal_code": "94000", "country": "US"}


def fake_provider() -> FakeProvider:
    return FakeProvider(webhook_secret=get_provider().webhook_secret)  # type: ignore[attr-defined]


class StrictFakeProvider(FakeProvider):
    """FakeProvider that, like Stripe, refuses an idempotency key replayed with different
    parameters (Stripe answers 400 idempotency_error, which reaches us as a ProviderError)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.params_by_key: dict[str, dict[str, Any]] = {}

    def charge_off_session(self, **kwargs: Any) -> ChargeResult:
        key = kwargs["idempotency_key"]
        params = {k: v for k, v in kwargs.items() if k != "idempotency_key"}
        seen = self.params_by_key.setdefault(key, params)
        if seen != params:
            raise ProviderError(
                "idempotency_error", "Keys for idempotent requests can only be used with the same parameters"
            )
        return super().charge_off_session(**kwargs)


class ProcessingFakeProvider(StrictFakeProvider):
    """Off-session charges on these cards come back `processing` (bank debits settle later)."""

    processing_cards: set[str]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.processing_cards = {"pm_card_processing"}

    def charge_off_session(self, **kwargs: Any) -> ChargeResult:
        result = super().charge_off_session(**kwargs)
        if kwargs["payment_method_id"] in self.processing_cards:
            if self.get_payment_intent(result.id).status == "succeeded":  # not settled yet
                self.set_intent_status(result.id, "processing")
            return ChargeResult(result.id, "processing")
        return result


def strict_provider() -> StrictFakeProvider:
    return StrictFakeProvider(webhook_secret=get_provider().webhook_secret)  # type: ignore[attr-defined]


def processing_provider() -> ProcessingFakeProvider:
    return ProcessingFakeProvider(webhook_secret=get_provider().webhook_secret)  # type: ignore[attr-defined]


def deliver_intent_event(
    db: Session,
    event_type: str,
    provider_payment_id: str,
    order_id: int,
    amount_cents: int,
    now: datetime,
    *,
    failure_code: str | None = None,
) -> None:
    """Store and process a payment_intent.* webhook the way the process_webhook job does."""
    n = next(_seq)
    obj: dict[str, Any] = {
        "id": provider_payment_id,
        "amount": amount_cents,
        "currency": "usd",
        "metadata": {"order_id": str(order_id)},
    }
    if event_type == "payment_intent.succeeded":
        obj["amount_received"] = amount_cents
    if failure_code is not None:
        obj["last_payment_error"] = {"code": failure_code, "message": "The bank debit failed."}
    event_id = f"evt_{provider_payment_id}_{n}"
    stored = payments_repo.insert_event(
        db,
        provider="stripe",
        event_id=event_id,
        type=event_type,
        payload={"id": event_id, "type": event_type, "created": int(now.timestamp()) + n, "data": {"object": obj}},
    )
    assert stored is not None
    webhooks.process(db, stored, payment_provider="fake", now=now)


def use_provider(monkeypatch: pytest.MonkeyPatch, fake: FakeProvider) -> None:
    """Make the renew_subscription job handler charge through `fake`."""
    monkeypatch.setattr("app.handlers.subscriptions.get_provider", lambda: fake)


@contextmanager
def api_overrides(
    client: TestClient, *, clock: Clock | None = None, fake: FakeProvider | None = None
) -> Iterator[None]:
    app = client.app
    if clock is not None:
        app.dependency_overrides[get_clock] = lambda: clock  # type: ignore[attr-defined]
    if fake is not None:
        app.dependency_overrides[get_provider] = lambda: fake  # type: ignore[attr-defined]
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_clock, None)  # type: ignore[attr-defined]
        app.dependency_overrides.pop(get_provider, None)  # type: ignore[attr-defined]


def login_at(client: TestClient, db: Session, user_id: int, now: datetime) -> None:
    """Log in with a session valid at `now` (the test clock), not the wall clock."""
    client.cookies.set(SESSION_COOKIE, create_session(db, user_id, now=now))


def make_user(db: Session, *, role: str = "customer", name: str = "Sub Scriber") -> int:
    n = next(_seq)
    return int(
        db.execute(
            text(
                "INSERT INTO users (email, password_hash, name, role, email_verified_at)"
                " VALUES (:email, 'x', :name, :role, now()) RETURNING id"
            ),
            {"email": f"subscriber{n}-{id(db)}@example.com", "name": name, "role": role},
        ).scalar_one()
    )


def make_recurring(
    db: Session,
    *,
    amount_cents: int = 1000,
    interval: str = "month",
    interval_count: int = 1,
    trial_days: int = 0,
    name: str | None = None,
    license: bool = False,
    download_url: str | None = None,
) -> tuple[int, int]:
    """A product with one recurring price. Returns (product_id, price_id)."""
    n = next(_seq)
    product_id = int(
        db.execute(
            text(
                "INSERT INTO products (slug, name, status, delivers_license_key, download_url)"
                " VALUES (:slug, :name, 'active', :lic, :dl) RETURNING id"
            ),
            {"slug": f"plan-{n}-{id(db)}", "name": name or f"Plan {n}", "lic": license, "dl": download_url},
        ).scalar_one()
    )
    price_id = int(
        db.execute(
            text(
                "INSERT INTO prices (product_id, amount_cents, kind, interval, interval_count, trial_days)"
                " VALUES (:pid, :amt, 'recurring', :interval, :count, :trial) RETURNING id"
            ),
            {
                "pid": product_id,
                "amt": amount_cents,
                "interval": interval,
                "count": interval_count,
                "trial": trial_days,
            },
        ).scalar_one()
    )
    return product_id, price_id


def add_card(
    db: Session, user_id: int, pm: str = "pm_card_visa", *, default: bool = True, created_at: datetime | None = None
) -> int:
    """A saved card. `created_at` defaults to the database's now(); pass the frozen test time
    when it matters how the card's age compares with a subscription's start."""
    if default:
        db.execute(text("UPDATE payment_methods SET is_default = false WHERE user_id = :u"), {"u": user_id})
    return int(
        db.execute(
            text(
                "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4,"
                " exp_month, exp_year, is_default, created_at)"
                " VALUES (:u, 'fake', :pm, 'visa', '4242', 12, 2035, :d, coalesce(:at, now())) RETURNING id"
            ),
            {"u": user_id, "pm": pm, "d": default, "at": created_at},
        ).scalar_one()
    )


def make_discount(
    db: Session,
    *,
    percent_off: int | None = None,
    amount_off_cents: int | None = None,
    duration: str = "repeating",
    duration_periods: int | None = 3,
) -> int:
    n = next(_seq)
    return int(
        db.execute(
            text(
                "INSERT INTO discounts (code, kind, percent_off, amount_off_cents, duration, duration_periods)"
                " VALUES (:code, :kind, :pct, :amt, :duration, :periods) RETURNING id"
            ),
            {
                "code": f"SUBS{n}X{id(db)}",
                "kind": "percent" if percent_off is not None else "amount",
                "pct": percent_off,
                "amt": amount_off_cents,
                "duration": duration,
                "periods": duration_periods if duration == "repeating" else None,
            },
        ).scalar_one()
    )


def paid_order(
    db: Session,
    user_id: int,
    lines: list[tuple[int, int]],
    *,
    paid_at: datetime,
    kind: str = "checkout",
    discount_id: int | None = None,
    line_discounts: list[int] | None = None,
    split: bool = False,
) -> int:
    """An order for `lines` [(price_id, quantity)], paid through fulfilment.mark_order_paid, so
    "order.paid" reaches the subscriptions subscriber exactly as it does after a webhook.
    `split` writes each unit as its own quantity-1 item (what checkout does for license keys)."""
    discounts = line_discounts or [0] * len(lines)
    items: list[dict[str, Any]] = []
    for (price_id, qty), disc in zip(lines, discounts, strict=True):
        row = db.execute(
            text(
                "SELECT pr.product_id, pr.amount_cents, pr.kind, p.name FROM prices pr"
                " JOIN products p ON p.id = pr.product_id WHERE pr.id = :id"
            ),
            {"id": price_id},
        ).one()
        units = [(1, disc if i == 0 else 0) for i in range(qty)] if split else [(qty, disc)]
        for q, d in units:
            items.append(
                {
                    "product_id": row.product_id,
                    "price_id": price_id,
                    "name": row.name,
                    "kind": row.kind,
                    "unit": int(row.amount_cents),
                    "qty": q,
                    "discount": d,
                    "total": int(row.amount_cents) * q - d,
                }
            )
    subtotal = sum(i["unit"] * i["qty"] for i in items)
    discount = sum(i["discount"] for i in items)
    order_id = int(
        db.execute(
            text(
                "INSERT INTO orders (user_id, kind, subtotal_cents, discount_cents, total_cents, discount_id,"
                " billing_address) VALUES (:u, :kind, :sub, :disc, :total, :did, CAST(:addr AS jsonb)) RETURNING id"
            ),
            {
                "u": user_id,
                "kind": kind,
                "sub": subtotal,
                "disc": discount,
                "total": subtotal - discount,
                "did": discount_id,
                "addr": json.dumps(ADDRESS),
            },
        ).scalar_one()
    )
    for i in items:
        db.execute(
            text(
                "INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,"
                " unit_amount_cents, quantity, discount_cents, line_total_cents)"
                " VALUES (:o, :product_id, :price_id, :name, :kind, :unit, :qty, :discount, :total)"
            ),
            {"o": order_id, **i},
        )
    order = orders_repo.lock(db, order_id)
    assert order is not None
    fulfilment.mark_order_paid(db, order, now=paid_at, payment_id=None)
    return order_id


def make_subscription(
    db: Session,
    user_id: int,
    price_id: int,
    *,
    status: str = "active",
    period_start: datetime = T0,
    period_end: datetime | None = None,
    anchor_day: int | None = None,
    payment_method_id: int | None = None,
    quantity: int = 1,
    cancel_at_period_end: bool = False,
    retry_count: int = 0,
    next_retry_at: datetime | None = None,
    discount_id: int | None = None,
    discount_periods_remaining: int | None = None,
) -> int:
    from app.domain.billing_periods import add_interval

    product_id = db.execute(text("SELECT product_id FROM prices WHERE id = :id"), {"id": price_id}).scalar_one()
    anchor = anchor_day or period_start.day
    end = period_end or add_interval(period_start, "month", 1, anchor)
    return int(
        db.execute(
            text(
                """
                INSERT INTO subscriptions (user_id, product_id, price_id, quantity, status, current_period_start,
                    current_period_end, anchor_day, payment_method_id, cancel_at_period_end, retry_count,
                    next_retry_at, discount_id, discount_periods_remaining, ended_at)
                VALUES (:u, :product, :price, :qty, :status, :start, :end, :anchor, :pm, :cancel, :retries,
                        :next_retry, :discount, :remaining, CASE WHEN :status = 'canceled' THEN :end END)
                RETURNING id
                """
            ),
            {
                "u": user_id,
                "product": product_id,
                "price": price_id,
                "qty": quantity,
                "status": status,
                "start": period_start,
                "end": end,
                "anchor": anchor,
                "pm": payment_method_id,
                "cancel": cancel_at_period_end,
                "retries": retry_count,
                "next_retry": next_retry_at,
                "discount": discount_id,
                "remaining": discount_periods_remaining,
            },
        ).scalar_one()
    )


def sub_row(db: Session, subscription_id: int) -> Any:
    return db.execute(text("SELECT * FROM subscriptions WHERE id = :id"), {"id": subscription_id}).one()


def sub_events(db: Session, subscription_id: int) -> list[Any]:
    return list(
        db.execute(
            text("SELECT * FROM subscription_events WHERE subscription_id = :id ORDER BY created_at, id"),
            {"id": subscription_id},
        ).all()
    )


def renewal_orders(db: Session, subscription_id: int) -> list[Any]:
    return list(
        db.execute(
            text("SELECT * FROM orders WHERE kind = 'renewal' AND subscription_id = :id ORDER BY period_start, id"),
            {"id": subscription_id},
        ).all()
    )


def emails(db: Session, template: str) -> list[Any]:
    return list(
        db.execute(
            text("SELECT * FROM jobs WHERE kind = 'send_email' AND payload->>'template' = :t ORDER BY id"),
            {"t": template},
        ).all()
    )


def receipts_for(db: Session, order_id: int) -> list[Any]:
    """Receipt emails for one order: the renewal receipt, or fulfilment's generic one (they
    share the dedupe key, so there is never more than one)."""
    return list(
        db.execute(
            text(
                "SELECT * FROM jobs WHERE kind = 'send_email'"
                " AND payload->>'template' IN ('receipt', 'renewal_receipt') AND dedupe_key = :k ORDER BY id"
            ),
            {"k": f"email:receipt:{order_id}"},
        ).all()
    )


def jobs_of(db: Session, kind: str) -> list[Any]:
    return list(db.execute(text("SELECT * FROM jobs WHERE kind = :k ORDER BY id"), {"k": kind}).all())


def run_jobs(db: Session, clock: Clock, *, kinds: set[str]) -> int:
    """Run due jobs of `kinds` in the test's own session (a separate worker connection can't
    see the rolled-back test's data). Other kinds are put back untouched."""
    ran = 0
    for _ in range(20):
        progressed = False
        for job in queue.claim(db, "test-worker", now=clock.now(), limit=100):
            if job.kind not in kinds:
                db.execute(
                    text(
                        "UPDATE jobs SET status = 'queued', locked_by = NULL, locked_until = NULL,"
                        " attempts = attempts - 1 WHERE id = :id"
                    ),
                    {"id": job.id},
                )
                continue
            handler = get_handler(job.kind)
            assert handler is not None, job.kind
            handler(db, job.payload, clock)
            assert queue.complete(db, job.id, "test-worker", now=clock.now())
            ran += 1
            progressed = True
        db.commit()
        if not progressed:
            break
    return ran


def tick(db: Session, clock: Clock) -> int:
    """One scheduler pass, then run the renewal jobs it enqueued. Returns how many ran."""
    from app.services import subscriptions as service

    service.schedule(db, now=clock.now())
    db.commit()
    return run_jobs(db, clock, kinds={"renew_subscription"})
