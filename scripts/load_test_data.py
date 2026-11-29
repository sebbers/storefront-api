"""Realistic volume for load and query-plan testing, generated inside Postgres.

    uv run python -m scripts.load_test_data                 # scale 1: the full set below
    uv run python -m scripts.load_test_data --scale 0.1     # a tenth of everything
    DATABASE_URL=postgresql+psycopg://localhost:5433/storefront_perf uv run python -m scripts.load_test_data

At --scale 1:

    100,000 customers (+1 admin)       password for all of them: LOAD_PASSWORD below
    1,000,000 orders over two years    ~1.4M items, one payment each (failed ones too)
    ~3% refunded                       2% in full, 1% partially
    20,000 subscriptions               monthly and yearly; active, past_due, trialing, canceled
                                       (cancellations spread over each one's lifetime, none in the future)
    2,000,000 analytics events         page views, carts, checkouts; a fifth are order_paid, for a
                                       uniform random sample of paid orders (any date range has some)
    ~500,000 jobs                      mostly succeeded receipts, a few queued and dead
    ledger entries                     one balanced transaction per payment and refund

Everything is set-based SQL (generate_series, INSERT ... SELECT, temporary tables): no rows
travel through Python, so scale 1 takes minutes, not hours. Every CHECK, foreign key,
unique index and trigger stays on, so the data is valid by construction. The catalog (8
categories, 200 products) doesn't scale: real stores have few products and many orders.

Distributions are skewed the way shops are: a few customers place many orders (user picked
with random()^2), order times spread over two years with more recent volume, most orders
have one line. `--seed` makes a run reproducible.

Refuses to run against a database that already has orders unless --force, and always refuses
ENV=prod. Each run tags its rows (emails, order numbers) so a forced second run never collides.
"""

import argparse
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, text

from app.auth.passwords import hash_password
from app.clock import SystemClock
from app.config import get_settings

LOAD_PASSWORD = "load-test-password"
ADMIN_EMAIL_DOMAIN = "admin.load.test"

BASE = {
    "customers": 100_000,
    "orders": 1_000_000,
    "subscriptions": 20_000,
    "events": 2_000_000,
}
PRODUCTS = 200
CATEGORIES = 8
RECURRING_EVERY = 5  # every 5th product is also sold as a subscription


@dataclass(frozen=True)
class Plan:
    customers: int
    orders: int
    subscriptions: int
    events: int

    @staticmethod
    def at(scale: float) -> "Plan":
        if scale <= 0:
            raise ValueError("scale must be positive")
        n = {k: max(1, round(v * scale)) for k, v in BASE.items()}
        n["subscriptions"] = min(n["subscriptions"], n["customers"])  # one per customer at most
        return Plan(**n)


class Refused(Exception):
    pass


def _exec(conn: Connection, sql: str, params: dict[str, Any] | None = None) -> int:
    result = conn.execute(text(sql), params or {})
    return result.rowcount if result.rowcount is not None else 0


def check_target(conn: Connection, *, force: bool) -> None:
    if get_settings().env == "prod":
        raise Refused("refusing to generate load-test data with ENV=prod")
    existing = conn.execute(text("SELECT count(*) FROM (SELECT 1 FROM orders LIMIT 1) t")).scalar_one()
    if existing and not force:
        raise Refused("this database already has orders; pass --force to add load-test data anyway")


def generate(
    conn: Connection,
    *,
    scale: float = 1.0,
    seed: float = 0.42,
    now: datetime,
    force: bool = False,
    ledger: bool = True,
    run: str | None = None,
    log: Any = None,
) -> dict[str, int]:
    """Insert the load-test data on `conn` without committing (the caller owns the
    transaction). Returns rows inserted per table. `run` tags this run's rows (a random
    6-hex-digit tag by default)."""
    plan = Plan.at(scale)
    check_target(conn, force=force)
    say = log or (lambda *_: None)
    run = run or secrets.token_hex(3)
    counts: dict[str, int] = {}
    p: dict[str, Any] = {
        "run": run,
        "now": now,
        "customers": plan.customers,
        "orders": plan.orders,
        "subs": plan.subscriptions,
        "events": plan.events,
        "products": PRODUCTS,
        "categories": CATEGORIES,
        "recurring_every": RECURRING_EVERY,
        "seed": seed,
        "hash": hash_password(LOAD_PASSWORD),
    }

    def step(name: str, sql: str) -> None:
        started = time.perf_counter()
        n = _exec(conn, sql, p)
        counts[name] = counts.get(name, 0) + max(n, 0)
        say(f"  {name:<24} {max(n, 0):>10,} rows  {time.perf_counter() - started:6.1f}s")

    _exec(conn, "SET LOCAL synchronous_commit = off")
    _exec(conn, "SELECT setseed(:seed)", p)
    for t in ("lt_users", "lt_products", "lt_orders", "lt_items", "lt_recurring"):
        _exec(conn, f"DROP TABLE IF EXISTS {t}")

    # ---------------------------------------------------------------- catalog
    step(
        "categories",
        """
        INSERT INTO categories (slug, name, position)
        SELECT 'lt-' || :run || '-' || c, initcap(w) || ' Tools', c
          FROM generate_series(1, :categories) c,
               LATERAL (SELECT (ARRAY['design','audio','video','developer','office','security',
                                      'photo','writing'])[1 + (c - 1) % 8] AS w) words
        """,
    )
    step(
        "products",
        """
        INSERT INTO products (slug, name, description, status, category_id, delivers_license_key, created_at)
        SELECT 'lt-' || :run || '-p' || i,
               (ARRAY['Pixel','Sonic','Frame','Code','Sheet','Vault','Lens','Quill','Nimbus','Forge'])[1 + i % 10]
                 || ' ' || (ARRAY['Studio','Pro','Kit','Suite','Toolbox','Pack','Lab','Engine'])[1 + (i / 10) % 8]
                 || ' ' || i,
               'Load-test product ' || i,
               CASE WHEN i % 25 = 0 THEN 'archived' ELSE 'active' END,
               (SELECT id FROM categories WHERE slug = 'lt-' || :run || '-' || (1 + i % :categories)),
               i % 3 = 0,
               :now - make_interval(days => 700 - i)
          FROM generate_series(1, :products) i
        """,
    )
    step(
        "product_images",
        """
        INSERT INTO product_images (product_id, url, alt, position)
        SELECT p.id, 'https://img.example.com/lt/' || p.id || '/' || pos || '.png', p.name, pos
          FROM products p, generate_series(0, 2) pos
         WHERE p.slug LIKE 'lt-' || :run || '-p%' AND pos <= p.id % 3
        """,
    )
    step(
        "prices",
        """
        INSERT INTO prices (product_id, amount_cents, kind, interval, trial_days)
        SELECT p.id, (ARRAY[900, 1900, 2900, 4900, 7900, 9900, 14900, 29900])[1 + p.id % 8], 'one_time', NULL, 0
          FROM products p WHERE p.slug LIKE 'lt-' || :run || '-p%'
        UNION ALL
        SELECT p.id, v.amount, 'recurring', v.interval, v.trial
          FROM products p
          CROSS JOIN (VALUES (900, 'month', 14), (9000, 'year', 0)) v(amount, interval, trial)
         WHERE p.slug LIKE 'lt-' || :run || '-p%' AND p.id % :recurring_every = 0
        """,
    )
    _exec(
        conn,
        """
        CREATE TEMP TABLE lt_products ON COMMIT DROP AS
        SELECT row_number() OVER (ORDER BY p.id)::int AS rn, p.id AS product_id, pr.id AS price_id,
               p.name, pr.amount_cents
          FROM products p JOIN prices pr ON pr.product_id = p.id AND pr.kind = 'one_time'
         WHERE p.slug LIKE 'lt-' || :run || '-p%' AND p.status = 'active'
        """,
        p,
    )
    p["active_products"] = conn.execute(text("SELECT count(*) FROM lt_products")).scalar_one()

    # ---------------------------------------------------------------- customers
    step(
        "users",
        """
        INSERT INTO users (email, password_hash, name, role, email_verified_at, created_at, updated_at)
        SELECT 'load' || :run || '.' || i || '@example.test', :hash,
               (ARRAY['Ada','Grace','Linus','Margaret','Ken','Barbara','Dennis','Frances','Alan','Radia'])[1 + i % 10]
                 || ' ' || (ARRAY['Lovelace','Hopper','Torvalds','Hamilton','Thompson','Liskov','Ritchie',
                                  'Allen','Turing','Perlman'])[1 + (i / 10) % 10],
               'customer', t, t, t
          FROM (SELECT i, :now - make_interval(secs => (730 * 86400 * random())::int) AS t
                  FROM generate_series(1, :customers) i) g
        """,
    )
    step(
        "admin",
        """
        INSERT INTO users (email, password_hash, name, role, email_verified_at)
        VALUES ('load' || :run || '@admin.load.test', :hash, 'Load Admin', 'admin', :now)
        """,
    )
    _exec(
        conn,
        """
        CREATE TEMP TABLE lt_users ON COMMIT DROP AS
        SELECT row_number() OVER (ORDER BY id)::int AS rn, id
          FROM users WHERE email LIKE 'load' || :run || '.%@example.test'
        """,
        p,
    )
    _exec(conn, "CREATE UNIQUE INDEX ON lt_users (rn)")

    # ---------------------------------------------------------------- orders
    # Plan every order first (who, when, outcome, how many lines), then its lines, so the
    # order totals are exact sums of the line snapshots the CHECK constraints demand.
    _exec(
        conn,
        """
        CREATE TEMP TABLE lt_orders ON COMMIT DROP AS
        SELECT i AS idx,
               1 + floor(power(random(), 2) * :customers)::int AS user_rn,
               -- sqrt skews toward recent: volume grows over the two years.
               :now - make_interval(secs => ((1 - sqrt(random())) * 730 * 86400)::int) AS created_at,
               CASE WHEN r < 0.02 THEN 'refunded'
                    WHEN r < 0.03 THEN 'partially_refunded'
                    WHEN r < 0.06 THEN 'failed'
                    WHEN r < 0.075 THEN 'pending'
                    WHEN r < 0.08 THEN 'canceled'
                    ELSE 'paid' END AS status,
               1 + (random() < 0.3)::int + (random() < 0.1)::int AS lines,
               CASE WHEN random() < 0.5 THEN 725 ELSE 0 END AS tax_bps,
               random() < 0.05 AS discounted
          FROM (SELECT i, random() AS r FROM generate_series(1, :orders) i) g
        """,
        p,
    )
    _exec(
        conn,
        """
        CREATE TEMP TABLE lt_items ON COMMIT DROP AS
        SELECT x.idx, x.line, lp.product_id, lp.price_id, lp.name, lp.amount_cents AS unit, x.qty,
               CASE WHEN x.discounted THEN lp.amount_cents * x.qty / 10 ELSE 0 END AS discount,
               ((lp.amount_cents * x.qty - CASE WHEN x.discounted THEN lp.amount_cents * x.qty / 10 ELSE 0 END)
                 * x.tax_bps + 5000) / 10000 AS tax,
               x.tax_bps
          FROM (SELECT o.idx, l AS line, o.tax_bps, o.discounted,
                       1 + floor(random() * :active_products)::int AS prn,
                       CASE WHEN random() < 0.1 THEN 2 ELSE 1 END AS qty
                  FROM lt_orders o, generate_series(1, o.lines) l) x
          JOIN lt_products lp ON lp.rn = x.prn
        """,
        p,
    )
    step(
        "orders",
        """
        INSERT INTO orders (number, user_id, kind, status, subtotal_cents, discount_cents, tax_cents, total_cents,
                            billing_address, paid_at, created_at, updated_at)
        SELECT 'LT' || :run || '-' || o.idx, u.id, 'checkout', o.status, s.subtotal, s.discount, s.tax,
               s.subtotal - s.discount + s.tax,
               jsonb_build_object('country', 'US', 'region', CASE WHEN o.tax_bps > 0 THEN 'CA' ELSE 'OR' END),
               CASE WHEN o.status IN ('paid', 'refunded', 'partially_refunded')
                    THEN o.created_at + interval '40 seconds' END,
               o.created_at, o.created_at
          FROM lt_orders o
          JOIN lt_users u ON u.rn = o.user_rn
          JOIN (SELECT idx, sum(unit * qty) AS subtotal, sum(discount) AS discount, sum(tax) AS tax
                  FROM lt_items GROUP BY idx) s ON s.idx = o.idx
         ORDER BY o.created_at
        """,
    )
    _exec(conn, "ALTER TABLE lt_orders ADD COLUMN order_id bigint")
    _exec(
        conn,
        """
        UPDATE lt_orders o SET order_id = x.id
          FROM orders x WHERE x.number = 'LT' || :run || '-' || o.idx
        """,
        p,
    )
    _exec(conn, "CREATE UNIQUE INDEX ON lt_orders (idx)")
    step(
        "order_items",
        """
        INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind, unit_amount_cents,
                                 quantity, discount_cents, tax_cents, tax_rate_bps, tax_jurisdiction,
                                 line_total_cents, created_at)
        SELECT o.order_id, i.product_id, i.price_id, i.name, 'one_time', i.unit, i.qty, i.discount, i.tax,
               i.tax_bps, CASE WHEN i.tax_bps > 0 THEN 'CA' END,
               i.unit * i.qty - i.discount + i.tax, o.created_at
          FROM lt_items i JOIN lt_orders o ON o.idx = i.idx
         ORDER BY o.order_id, i.line
        """,
    )
    step(
        "payments",
        """
        INSERT INTO payments (order_id, provider, provider_payment_id, amount_cents, status, failure_code,
                              created_at, updated_at)
        SELECT x.id, 'fake', 'pi_lt' || :run || '_' || x.id, x.total_cents,
               CASE x.status WHEN 'failed' THEN 'failed' WHEN 'pending' THEN 'processing'
                             WHEN 'canceled' THEN 'canceled' ELSE 'succeeded' END,
               CASE WHEN x.status = 'failed' THEN 'card_declined' END,
               x.created_at + interval '5 seconds', coalesce(x.paid_at, x.created_at + interval '5 seconds')
          FROM orders x
         WHERE x.number LIKE 'LT' || :run || '-%' AND x.total_cents > 0
        """,
    )
    step(
        "refunds",
        """
        INSERT INTO refunds (payment_id, amount_cents, reason, status, provider_refund_id, created_at, updated_at)
        SELECT pay.id,
               CASE WHEN x.status = 'refunded' THEN x.total_cents ELSE greatest(x.total_cents / 2, 1) END,
               'requested_by_customer', 'succeeded', 're_lt' || :run || '_' || pay.id, t, t
          FROM orders x
          JOIN payments pay ON pay.order_id = x.id
          CROSS JOIN LATERAL (SELECT least(x.paid_at + make_interval(days => (random() * 30)::int), :now) AS t) ts
         WHERE x.number LIKE 'LT' || :run || '-%' AND x.status IN ('refunded', 'partially_refunded')
        """,
    )

    # ---------------------------------------------------------------- subscriptions
    _exec(
        conn,
        """
        CREATE TEMP TABLE lt_recurring ON COMMIT DROP AS
        SELECT row_number() OVER (ORDER BY pr.id)::int - 1 AS rn, pr.id, pr.product_id, pr.interval
          FROM prices pr JOIN products p ON p.id = pr.product_id
         WHERE pr.kind = 'recurring' AND p.slug LIKE 'lt-' || :run || '-p%'
        """,
        p,
    )
    p["recurring_prices"] = conn.execute(text("SELECT count(*) FROM lt_recurring")).scalar_one()
    step(
        "subscriptions",
        """
        INSERT INTO subscriptions (user_id, product_id, price_id, status, current_period_start,
                                   current_period_end, anchor_day, cancel_at_period_end, canceled_at, ended_at,
                                   created_at, updated_at)
        SELECT s.user_id, pr.product_id, pr.id, s.status, s.start,
               s.start + CASE pr.interval WHEN 'year' THEN interval '1 year' ELSE interval '1 month' END,
               extract(day FROM s.start AT TIME ZONE 'UTC')::int,
               s.status = 'active' AND s.r2 < 0.05,
               s.ended, s.ended, s.created, coalesce(s.ended, s.start)
          FROM (
                -- A canceled subscription ended at some point of its lifetime (between creation
                -- and now, never in the future), in the period that started up to 28 days
                -- before that. Live ones are in a period that started in the last 28 days.
                SELECT y.user_id, y.k, y.status, y.r2, y.created, y.ended,
                       CASE WHEN y.status = 'canceled'
                            THEN greatest(y.created, y.ended - make_interval(secs => (y.r4 * 28 * 86400)::int))
                            ELSE CAST(:now AS timestamptz) - make_interval(secs => (y.r4 * 28 * 86400)::int)
                       END AS start
                  FROM (
                        SELECT x.*, CASE WHEN x.status = 'canceled'
                                         -- In exact seconds: an interval in days would move by an
                                         -- hour across a DST change in the session's time zone.
                                         THEN least(x.created + make_interval(secs => x.r3 * extract(
                                                        epoch FROM CAST(:now AS timestamptz) - x.created)),
                                                    CAST(:now AS timestamptz)) END AS ended
                          FROM (
                                SELECT w.*,
                                       CASE WHEN w.r < 0.70 THEN 'active' WHEN w.r < 0.75 THEN 'past_due'
                                            WHEN w.r < 0.80 THEN 'trialing' ELSE 'canceled' END AS status
                                  FROM (
                                        -- One subscription per sampled customer, so "one live per
                                        -- customer and product" holds by construction. (Every
                                        -- random() is drawn here, not next to ORDER BY random():
                                        -- Postgres would sort by that same column and every
                                        -- customer sampled would be "active".)
                                        SELECT u.id AS user_id, u.k, random() AS r, random() AS r2,
                                               random() AS r3, random() AS r4,
                                               CAST(:now AS timestamptz)
                                                 - make_interval(days => (30 + random() * 600)::int) AS created
                                          FROM (SELECT id, row_number() OVER (ORDER BY id) AS k
                                                  FROM lt_users ORDER BY random() LIMIT :subs) u
                                       ) w
                               ) x
                       ) y
               ) s
          JOIN lt_recurring pr ON pr.rn = s.k % :recurring_prices
        """,
    )
    step(
        "subscription_events",
        """
        INSERT INTO subscription_events (subscription_id, from_status, to_status, reason, created_at)
        SELECT s.id, NULL, CASE WHEN s.status = 'trialing' THEN 'trialing' ELSE 'active' END, 'started', s.created_at
          FROM subscriptions s JOIN lt_users u ON u.id = s.user_id
        UNION ALL
        -- Canceled: the transition is the moment it ended. Past due: when the current period
        -- (whose renewal failed) started.
        SELECT s.id, 'active', s.status, 'load_test', coalesce(s.ended_at, s.current_period_start)
          FROM subscriptions s JOIN lt_users u ON u.id = s.user_id
         WHERE s.status IN ('past_due', 'canceled')
        """,
    )

    # ---------------------------------------------------------------- events
    step(
        "events.order_paid",
        """
        INSERT INTO events (visitor_id, user_id, name, properties, occurred_at)
        SELECT 'v-lt' || :run || '-' || u.rn, o.user_id, 'order_paid',
               jsonb_build_object('order_id', o.id, 'kind', 'checkout', 'total_cents', o.total_cents), o.paid_at
          FROM (
                -- A uniform random sample of paid orders, so every date range (the recent ones
                -- the dashboard shows by default included) has conversions in proportion to
                -- its orders. The draw is a column ordered by in this inner query; the outer
                -- ORDER BY only lays the rows out in time order.
                SELECT sample.id, sample.user_id, sample.total_cents, sample.paid_at
                  FROM (SELECT x.id, x.user_id, x.total_cents, x.paid_at, random() AS draw
                          FROM orders x
                         WHERE x.number LIKE 'LT' || :run || '-%' AND x.paid_at IS NOT NULL) sample
                 ORDER BY sample.draw
                 LIMIT greatest(:events / 5, 1)
               ) o
          JOIN lt_users u ON u.id = o.user_id
         ORDER BY o.paid_at
        """,
    )
    p["generic_events"] = max(plan.events - counts["events.order_paid"], 0)
    step(
        "events",
        """
        INSERT INTO events (visitor_id, user_id, name, properties, occurred_at)
        SELECT 'v-lt' || :run || '-' || v, CASE WHEN v <= :customers AND random() < 0.4 THEN u.id END,
               CASE WHEN r < 0.75 THEN 'page_view' WHEN r < 0.90 THEN 'add_to_cart' ELSE 'checkout_started' END,
               jsonb_build_object('path', '/products/lt-' || (1 + i % :products)),
               :now - make_interval(secs => ((1 - sqrt(random())) * 730 * 86400)::int)
          FROM (SELECT i, 1 + floor(power(random(), 2) * :customers * 3)::int AS v, random() AS r
                  FROM generate_series(1, :generic_events) i) g
          LEFT JOIN lt_users u ON u.rn = g.v
         ORDER BY 5
        """,
    )

    # ---------------------------------------------------------------- jobs
    step(
        "jobs",
        """
        INSERT INTO jobs (kind, payload, dedupe_key, status, run_at, attempts, finished_at, created_at, updated_at)
        SELECT 'send_email', jsonb_build_object('template', 'receipt', 'order_id', o.id),
               'receipt:lt' || :run || ':' || o.id, 'succeeded', o.paid_at, 1, o.paid_at + interval '2 seconds',
               o.paid_at, o.paid_at
          FROM orders o
         WHERE o.number LIKE 'LT' || :run || '-%' AND o.paid_at IS NOT NULL AND o.id % 2 = 0
        UNION ALL
        SELECT (ARRAY['send_email', 'process_webhook', 'renew_subscription'])[1 + g % 3], '{}'::jsonb, NULL,
               CASE WHEN g % 5 = 0 THEN 'dead' ELSE 'queued' END,
               :now - make_interval(secs => g % 600), CASE WHEN g % 5 = 0 THEN 5 ELSE 0 END,
               CASE WHEN g % 5 = 0 THEN :now END, :now, :now
          FROM generate_series(1, greatest(:orders / 4000, 5)) g
        """,
    )

    # ---------------------------------------------------------------- ledger
    if ledger:
        _ledger(conn, p, step)
    return counts


def _ledger(conn: Connection, p: dict[str, Any], step: Any) -> None:
    """Double-entry: a payment debits cash and credits revenue and tax payable; a refund
    reverses it, proportionally. Every transaction sums to zero (the deferred trigger checks)."""
    _exec(
        conn,
        """
        INSERT INTO ledger_accounts (code, name, type) VALUES
            ('cash:fake', 'Cash (fake provider)', 'asset'),
            ('revenue:sales', 'Sales revenue', 'revenue'),
            ('liability:tax_payable', 'Sales tax payable', 'liability'),
            ('expense:refunds', 'Refunds', 'expense')
        ON CONFLICT (code) DO NOTHING
        """,
    )
    step(
        "ledger_transactions",
        """
        INSERT INTO ledger_transactions (description, source_type, source_id, occurred_at)
        SELECT 'Payment for ' || o.number, 'payment', pay.id, o.paid_at
          FROM payments pay JOIN orders o ON o.id = pay.order_id
         WHERE o.number LIKE 'LT' || :run || '-%' AND pay.status = 'succeeded'
        UNION ALL
        SELECT 'Refund for ' || o.number, 'refund', r.id, r.created_at
          FROM refunds r JOIN payments pay ON pay.id = r.payment_id JOIN orders o ON o.id = pay.order_id
         WHERE o.number LIKE 'LT' || :run || '-%'
        """,
    )
    step(
        "ledger_entries",
        """
        WITH acct AS (SELECT code, id FROM ledger_accounts),
        pay AS (
            SELECT t.id AS tx, o.total_cents AS total, o.tax_cents AS tax
              FROM ledger_transactions t
              JOIN payments pay ON t.source_type = 'payment' AND pay.id = t.source_id
              JOIN orders o ON o.id = pay.order_id
             WHERE o.number LIKE 'LT' || :run || '-%'
        ),
        ref AS (
            SELECT t.id AS tx, r.amount_cents AS total
              FROM ledger_transactions t
              JOIN refunds r ON t.source_type = 'refund' AND r.id = t.source_id
              JOIN payments pay ON pay.id = r.payment_id
              JOIN orders o ON o.id = pay.order_id
             WHERE o.number LIKE 'LT' || :run || '-%'
        )
        INSERT INTO ledger_entries (transaction_id, account_id, amount_cents)
        SELECT tx, (SELECT id FROM acct WHERE code = 'cash:fake'), total FROM pay
        UNION ALL
        SELECT tx, (SELECT id FROM acct WHERE code = 'revenue:sales'), -(total - tax) FROM pay WHERE total - tax <> 0
        UNION ALL
        SELECT tx, (SELECT id FROM acct WHERE code = 'liability:tax_payable'), -tax FROM pay WHERE tax <> 0
        UNION ALL
        SELECT tx, (SELECT id FROM acct WHERE code = 'expense:refunds'), total FROM ref
        UNION ALL
        SELECT tx, (SELECT id FROM acct WHERE code = 'cash:fake'), -total FROM ref
        """,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--scale", type=float, default=1.0, help="1.0 = 100k customers, 1M orders (default)")
    parser.add_argument("--seed", type=float, default=0.42, help="setseed() value in [-1, 1] for repeatable data")
    parser.add_argument("--force", action="store_true", help="add data even if the database already has orders")
    parser.add_argument("--no-ledger", action="store_true", help="skip ledger transactions and entries")
    args = parser.parse_args(argv)

    from app.db import get_engine

    engine = get_engine()
    now = SystemClock().now().astimezone(UTC)
    plan = Plan.at(args.scale)
    run = secrets.token_hex(3)
    print(f"load_test_data: run {run}, scale {args.scale} -> {plan}")
    print(f"  into {engine.url.render_as_string(hide_password=True)}")
    started = time.perf_counter()
    try:
        with engine.begin() as conn:
            counts = generate(
                conn,
                scale=args.scale,
                seed=args.seed,
                now=now,
                force=args.force,
                ledger=not args.no_ledger,
                run=run,
                log=print,
            )
            print("  committing (deferred ledger balance checks run now)...")
    except Refused as exc:
        print(f"load_test_data: {exc}", file=sys.stderr)
        return 2
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("ANALYZE"))
    total = sum(counts.values())
    print(f"load_test_data: {total:,} rows in {time.perf_counter() - started:.1f}s (ANALYZEd)")
    print(f"  customers: load{run}.<1..{plan.customers}>@example.test, admin: load{run}@{ADMIN_EMAIL_DOMAIN}")
    print(f"  password {LOAD_PASSWORD!r}; order numbers LT{run}-<n>. For k6: RUN={run}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
