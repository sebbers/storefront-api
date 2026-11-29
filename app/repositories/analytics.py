"""SQL for analytics: tracking events, experiments and their assignments, and the admin
dashboard metrics. Every value is a bound parameter.

Time buckets are UTC calendar days. Range filters are half-open, `[start, end)`, on the raw
timestamptz column so they can use an index; only the bucketing converts to a date.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count

# ---------------------------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class NewEvent:
    name: str
    properties: dict[str, Any]


def insert_events(
    session: Session, *, visitor_id: str, user_id: int | None, events: Sequence[NewEvent], occurred_at: datetime
) -> int:
    """One multi-row INSERT for the whole batch: unnest() turns the parallel arrays into rows."""
    if not events:
        return 0
    session.execute(
        text(
            """
            INSERT INTO events (visitor_id, user_id, name, properties, occurred_at)
            SELECT :vid, :uid, e.name, e.props::jsonb, :at
              FROM unnest(CAST(:names AS text[]), CAST(:props AS text[])) AS e(name, props)
            """
        ),
        {
            "vid": visitor_id,
            "uid": user_id,
            "names": [e.name for e in events],
            "props": [json.dumps(e.properties) for e in events],
            "at": occurred_at,
        },
    )
    return len(events)


def link_visitor_to_user(session: Session, *, visitor_id: str, user_id: int) -> tuple[int, int]:
    """Attribute an anonymous visitor's history to the user who just logged in. Rows already
    linked to someone (a shared computer) are left alone. Returns (assignments, events) updated."""
    assignments = execute_count(
        session,
        text("UPDATE experiment_assignments SET user_id = :uid WHERE visitor_id = :vid AND user_id IS NULL"),
        {"uid": user_id, "vid": visitor_id},
    )
    events = execute_count(
        session,
        text("UPDATE events SET user_id = :uid WHERE visitor_id = :vid AND user_id IS NULL"),
        {"uid": user_id, "vid": visitor_id},
    )
    return assignments, events


@dataclass(frozen=True)
class PaidOrder:
    id: int
    user_id: int
    kind: str
    total_cents: int
    currency: str
    paid_at: datetime | None


def get_order_for_event(session: Session, order_id: int) -> PaidOrder | None:
    row = session.execute(
        text("SELECT id, user_id, kind, total_cents, currency, paid_at FROM orders WHERE id = :id"),
        {"id": order_id},
    ).one_or_none()
    if row is None:
        return None
    return PaidOrder(row.id, row.user_id, row.kind, row.total_cents, row.currency.strip(), row.paid_at)


# How far back from the payment to look for the buyer's checkout_started event.
CHECKOUT_LOOKBACK = timedelta(days=7)


# Module-level so a test can EXPLAIN exactly this statement.
CHECKOUT_VISITOR_SQL = """
    SELECT visitor_id
      FROM events
     WHERE user_id = :uid
       AND occurred_at >= :since
       AND occurred_at <= :paid_at
       AND name = 'checkout_started'
     ORDER BY occurred_at DESC, id DESC
     LIMIT 1
"""


def checkout_visitor_for_user(session: Session, *, user_id: int, paid_at: datetime) -> str | None:
    """The visitor id the user started checkout from: their newest checkout_started event in
    the week before the payment. Used to attach the server-side order_paid event to the same
    visitor, so the funnel's last step lines up with the step before it.

    This runs inside the transaction that marks the order paid, so it must stay cheap at a
    million events. events_user_idx (user_id, occurred_at) WHERE user_id IS NOT NULL (migration
    0009) narrows the scan to this one user's week of events, newest first, and the name filter
    runs on those few rows. Postgres already picks that index for this query, with a custom or
    a generic plan: the strict `=` on user_id implies the partial index's `user_id IS NOT
    NULL`, so no extra predicate is needed. The statement is module-level so a test can
    EXPLAIN it and catch a regression (a rewrite, or an index change, that loses the plan)."""
    return session.execute(
        text(CHECKOUT_VISITOR_SQL), {"uid": user_id, "since": paid_at - CHECKOUT_LOOKBACK, "paid_at": paid_at}
    ).scalar_one_or_none()


def insert_order_paid_event(
    session: Session,
    *,
    visitor_id: str,
    user_id: int,
    order_id: int,
    kind: str,
    total_cents: int,
    paid_at: datetime,
) -> bool:
    """Record order_paid once per order. Returns whether a row was inserted.

    The unique partial index events_order_paid_once ((properties->>'order_id')) WHERE name =
    'order_paid' (migration 0009) is the arbiter: ON CONFLICT names the same expression and
    predicate so Postgres infers that index. Two deliveries racing in separate transactions
    are handled by the index itself: the second INSERT finds the first one's uncommitted
    entry, waits for that transaction, and then does nothing if it committed (or inserts if it
    rolled back). So the advisory lock the stage 1 version took is no longer needed and is
    gone: it serialized the same thing a second time and cost a lock round trip on every paid
    order. `properties.order_id` must stay a JSON number written by this function only; the
    public events API refuses the name order_paid, so a client can't pre-empt an order's row."""
    inserted = session.execute(
        text(
            """
            INSERT INTO events (visitor_id, user_id, name, properties, occurred_at)
            VALUES (:vid, :uid, 'order_paid', CAST(:props AS jsonb), :at)
            ON CONFLICT ((properties->>'order_id')) WHERE name = 'order_paid' DO NOTHING
            RETURNING id
            """
        ),
        {
            "vid": visitor_id,
            "uid": user_id,
            "props": json.dumps({"order_id": order_id, "kind": kind, "total_cents": total_cents}),
            "at": paid_at,
        },
    ).scalar_one_or_none()
    return inserted is not None


# ---------------------------------------------------------------------------------------------
# Experiments
# ---------------------------------------------------------------------------------------------

_EXPERIMENT_COLUMNS = "id, key, description, variants, status, started_at, stopped_at, created_at"


@dataclass(frozen=True)
class ExperimentRow:
    id: int
    key: str
    description: str
    variants: list[dict[str, Any]]
    status: str
    started_at: datetime | None
    stopped_at: datetime | None
    created_at: datetime


def _experiment(row: Row[Any]) -> ExperimentRow:
    return ExperimentRow(
        id=row.id,
        key=row.key,
        description=row.description,
        variants=list(row.variants),
        status=row.status,
        started_at=row.started_at,
        stopped_at=row.stopped_at,
        created_at=row.created_at,
    )


def insert_experiment(
    session: Session, *, key: str, description: str, variants: list[dict[str, Any]]
) -> ExperimentRow | None:
    """None when the key is taken (ON CONFLICT DO NOTHING returns no row)."""
    row = session.execute(
        text(
            f"""
            INSERT INTO experiments (key, description, variants)
            VALUES (:key, :description, CAST(:variants AS jsonb))
            ON CONFLICT (key) DO NOTHING
            RETURNING {_EXPERIMENT_COLUMNS}
            """
        ),
        {"key": key, "description": description, "variants": json.dumps(variants)},
    ).one_or_none()
    return None if row is None else _experiment(row)


def get_experiment(session: Session, experiment_id: int, *, for_update: bool = False) -> ExperimentRow | None:
    lock = " FOR UPDATE" if for_update else ""
    row = session.execute(
        text(f"SELECT {_EXPERIMENT_COLUMNS} FROM experiments WHERE id = :id{lock}"), {"id": experiment_id}
    ).one_or_none()
    return None if row is None else _experiment(row)


def get_experiment_by_key(session: Session, key: str) -> ExperimentRow | None:
    row = session.execute(
        text(f"SELECT {_EXPERIMENT_COLUMNS} FROM experiments WHERE key = :key"), {"key": key}
    ).one_or_none()
    return None if row is None else _experiment(row)


def list_experiments(session: Session, *, status: str | None, after_id: int | None, limit: int) -> list[ExperimentRow]:
    """Newest first, keyset-paginated on id."""
    rows = session.execute(
        text(
            f"""
            SELECT {_EXPERIMENT_COLUMNS} FROM experiments
             WHERE (CAST(:status AS text) IS NULL OR status = :status)
               AND (CAST(:after AS bigint) IS NULL OR id < :after)
             ORDER BY id DESC
             LIMIT :limit
            """
        ),
        {"status": status, "after": after_id, "limit": limit},
    ).all()
    return [_experiment(r) for r in rows]


def update_experiment(
    session: Session, experiment_id: int, *, description: str, variants: list[dict[str, Any]]
) -> ExperimentRow:
    row = session.execute(
        text(
            f"""
            UPDATE experiments SET description = :description, variants = CAST(:variants AS jsonb)
             WHERE id = :id
            RETURNING {_EXPERIMENT_COLUMNS}
            """
        ),
        {"id": experiment_id, "description": description, "variants": json.dumps(variants)},
    ).one()
    return _experiment(row)


def set_experiment_status(session: Session, experiment_id: int, *, status: str, at: datetime) -> ExperimentRow:
    """Moves the status and stamps started_at / stopped_at for the state being entered."""
    row = session.execute(
        text(
            f"""
            UPDATE experiments
               SET status = :status,
                   started_at = CASE WHEN :status = 'running' THEN :at ELSE started_at END,
                   stopped_at = CASE WHEN :status = 'stopped' THEN :at ELSE stopped_at END
             WHERE id = :id
            RETURNING {_EXPERIMENT_COLUMNS}
            """
        ),
        {"id": experiment_id, "status": status, "at": at},
    ).one()
    return _experiment(row)


def delete_experiment(session: Session, experiment_id: int) -> bool:
    return execute_count(session, text("DELETE FROM experiments WHERE id = :id"), {"id": experiment_id}) == 1


def get_assignment(session: Session, *, experiment_id: int, visitor_id: str) -> str | None:
    """The variant already recorded for this visitor, or None. A primary-key lookup."""
    found = session.execute(
        text("SELECT variant FROM experiment_assignments WHERE experiment_id = :eid AND visitor_id = :vid"),
        {"eid": experiment_id, "vid": visitor_id},
    ).scalar_one_or_none()
    return None if found is None else str(found)


def assign_once(
    session: Session, *, experiment_id: int, visitor_id: str, user_id: int | None, variant: str, at: datetime
) -> str:
    """Record the visitor's exposure exactly once and return the stored variant.

    ON CONFLICT DO NOTHING makes concurrent first requests safe: the primary key
    (experiment_id, visitor_id) lets one INSERT win; the loser waits for the winner's commit,
    inserts nothing, and the read-back (a new snapshot under READ COMMITTED) sees the winner's
    row. Reading back instead of trusting `variant` also keeps a visitor on the variant they were
    first shown."""
    session.execute(
        text(
            """
            INSERT INTO experiment_assignments (experiment_id, visitor_id, user_id, variant, assigned_at)
            VALUES (:eid, :vid, :uid, :variant, :at)
            ON CONFLICT (experiment_id, visitor_id) DO NOTHING
            """
        ),
        {"eid": experiment_id, "vid": visitor_id, "uid": user_id, "variant": variant, "at": at},
    )
    return str(
        session.execute(
            text("SELECT variant FROM experiment_assignments WHERE experiment_id = :eid AND visitor_id = :vid"),
            {"eid": experiment_id, "vid": visitor_id},
        ).scalar_one()
    )


@dataclass(frozen=True)
class VariantCounts:
    variant: str
    visitors: int
    conversions: int
    revenue_cents: int


def experiment_counts(session: Session, experiment_id: int) -> list[VariantCounts]:
    """Per variant: exposed visitors, converted visitors and the revenue they brought.

    An order_paid event can belong to an exposure by visitor id, or through the user the
    visitor was linked to on login, and only counts if it happened at or after the assignment
    and before the experiment stopped. One user on two devices can have two exposures, in two
    different variants, that both match the same order through user_id. So each order is first
    credited to exactly one exposure (the `credited` CTE): the exposure with the same visitor id
    if there is one, else the earliest eligible exposure. Without this, one order would count as
    a conversion (and its revenue) in both arms, and the arms would no longer be independent.

    Then each visitor is counted once (the per-visitor CTE), however many orders they placed."""
    rows = session.execute(
        text(
            """
            WITH exposed AS (
                SELECT a.visitor_id, a.user_id, a.variant, a.assigned_at, x.stopped_at
                  FROM experiment_assignments a
                  JOIN experiments x ON x.id = a.experiment_id
                 WHERE a.experiment_id = :eid
            ),
            credited AS (
                -- Every (order event, eligible exposure) pair, reduced to one exposure per event.
                -- DISTINCT ON keeps the first row per e.id in the ORDER BY: the exact visitor
                -- match first (true sorts after false, hence DESC), then the earliest exposure,
                -- then visitor_id so ties are deterministic.
                SELECT DISTINCT ON (e.id)
                       e.id                                     AS event_id,
                       ex.visitor_id,
                       (e.properties->>'total_cents')::bigint   AS total_cents
                  FROM exposed ex
                  JOIN events e
                    ON e.name = 'order_paid'
                   AND (e.visitor_id = ex.visitor_id
                        OR (ex.user_id IS NOT NULL AND e.user_id = ex.user_id))
                   AND e.occurred_at >= ex.assigned_at
                   AND (ex.stopped_at IS NULL OR e.occurred_at < ex.stopped_at)
                 ORDER BY e.id, (e.visitor_id = ex.visitor_id) DESC, ex.assigned_at, ex.visitor_id
            ),
            per_visitor AS (
                -- One row per exposed visitor; the LEFT JOIN keeps visitors who never bought.
                SELECT ex.visitor_id,
                       ex.variant,
                       count(c.event_id)                 AS orders,
                       coalesce(sum(c.total_cents), 0)   AS revenue_cents
                  FROM exposed ex
                  LEFT JOIN credited c ON c.visitor_id = ex.visitor_id
                 GROUP BY ex.visitor_id, ex.variant
            )
            SELECT variant,
                   count(*)                             AS visitors,
                   count(*) FILTER (WHERE orders > 0)   AS conversions,
                   coalesce(sum(revenue_cents), 0)      AS revenue_cents
              FROM per_visitor
             GROUP BY variant
            """
        ),
        {"eid": experiment_id},
    ).all()
    return [VariantCounts(r.variant, int(r.visitors), int(r.conversions), int(r.revenue_cents)) for r in rows]


# ---------------------------------------------------------------------------------------------
# Admin dashboard metrics
#
# Shared definitions:
#   * a paid order is one with paid_at set (paid, partially_refunded, refunded); it counts on
#     the UTC day of paid_at.
#   * refunds count when succeeded, on the UTC day they were created (cash basis: a refund in
#     March for a January order lowers March, January stays as it was reported).
#   * a "paying" subscription is active or past_due. past_due is still a customer until
#     dunning cancels it; trialing hasn't paid yet.
# ---------------------------------------------------------------------------------------------


def _range(start: date, end: date) -> dict[str, Any]:
    """Bound parameters for an inclusive UTC date range: the dates (for generate_series) and the
    half-open instant range [from_ts, to_ts) the timestamp filters compare against."""
    return {
        "start": start,
        "end": end,
        "from_ts": datetime.combine(start, time.min, tzinfo=UTC),
        "to_ts": datetime.combine(end + timedelta(days=1), time.min, tzinfo=UTC),
    }


@dataclass(frozen=True)
class DailyRevenue:
    day: date
    orders: int
    gross_cents: int
    refunds_cents: int
    net_cents: int
    cumulative_net_cents: int


def revenue_by_day(session: Session, *, start: date, end: date) -> list[DailyRevenue]:
    """One row per day in [start, end], including days with no sales (zeros, not gaps)."""
    rows = session.execute(
        text(
            """
            WITH days AS (
                -- The calendar spine. generate_series over dates fills every day, so a day
                -- with no orders still appears and LEFT JOINs to zero.
                SELECT d::date AS day
                  FROM generate_series(CAST(:start AS timestamp), CAST(:end AS timestamp), interval '1 day') AS d
            ),
            sales AS (
                SELECT (o.paid_at AT TIME ZONE 'UTC')::date AS day,
                       count(*)                             AS orders,
                       sum(o.total_cents)                   AS gross_cents
                  FROM orders o
                 WHERE o.paid_at >= :from_ts
                   AND o.paid_at <  :to_ts
                 GROUP BY 1
            ),
            refunded AS (
                SELECT (r.created_at AT TIME ZONE 'UTC')::date AS day,
                       sum(r.amount_cents)                     AS refunds_cents
                  FROM refunds r
                 WHERE r.status = 'succeeded'
                   AND r.created_at >= :from_ts
                   AND r.created_at <  :to_ts
                 GROUP BY 1
            )
            SELECT days.day,
                   coalesce(s.orders, 0)                                       AS orders,
                   coalesce(s.gross_cents, 0)                                  AS gross_cents,
                   coalesce(r.refunds_cents, 0)                                AS refunds_cents,
                   coalesce(s.gross_cents, 0) - coalesce(r.refunds_cents, 0)   AS net_cents,
                   -- Running total for the chart: a window over the ordered days.
                   sum(coalesce(s.gross_cents, 0) - coalesce(r.refunds_cents, 0))
                       OVER (ORDER BY days.day)                                AS cumulative_net_cents
              FROM days
              LEFT JOIN sales s    USING (day)
              LEFT JOIN refunded r USING (day)
             ORDER BY days.day
            """
        ),
        _range(start, end),
    ).all()
    return [
        DailyRevenue(
            r.day,
            int(r.orders),
            int(r.gross_cents),
            int(r.refunds_cents),
            int(r.net_cents),
            int(r.cumulative_net_cents),
        )
        for r in rows
    ]


@dataclass(frozen=True)
class Mrr:
    mrr_cents: int
    paying_subscriptions: int


def current_mrr(session: Session) -> Mrr:
    """Monthly recurring revenue right now: every paying subscription's price normalized to one
    month, times its quantity. A yearly price contributes amount / 12 (an every-3-months price
    amount / 3), rounded half-up to the cent per subscription before multiplying, so the total
    is a sum of whole cents. Discounts are ignored: MRR is list-price run rate."""
    row = session.execute(
        text(
            """
            WITH paying AS (
                SELECT s.quantity,
                       p.amount_cents,
                       CASE p.interval WHEN 'year' THEN 12 * p.interval_count
                                       ELSE p.interval_count END            AS months
                  FROM subscriptions s
                  JOIN prices p ON p.id = s.price_id
                 WHERE s.status IN ('active', 'past_due')
            )
            SELECT coalesce(sum(round(amount_cents::numeric / months) * quantity), 0)::bigint AS mrr_cents,
                   count(*)                                                                AS paying
              FROM paying
            """
        )
    ).one()
    return Mrr(int(row.mrr_cents), int(row.paying))


def active_subscriptions_by_day(session: Session, *, start: date, end: date) -> list[tuple[date, int]]:
    """Paying subscriptions at the end of each day (UTC midnight after it), from history.

    subscription_events is the append-only log of status changes. LEAD() pairs each change with
    the next one for the same subscription, turning the log into intervals
    [changed_at, next_change_at) during which the subscription had `to_status`. A day counts
    a subscription when a paying interval covers the instant the day ends."""
    rows = session.execute(
        text(
            """
            WITH intervals AS (
                SELECT subscription_id,
                       to_status,
                       created_at AS valid_from,
                       LEAD(created_at) OVER (PARTITION BY subscription_id ORDER BY created_at, id) AS valid_to
                  FROM subscription_events
            ),
            days AS (
                SELECT d::date AS day, (d + interval '1 day') AT TIME ZONE 'UTC' AS day_end
                  FROM generate_series(CAST(:start AS timestamp), CAST(:end AS timestamp), interval '1 day') AS d
            )
            SELECT days.day,
                   count(i.subscription_id) AS active
              FROM days
              LEFT JOIN intervals i
                     ON i.to_status IN ('active', 'past_due')
                    AND i.valid_from <= days.day_end
                    AND (i.valid_to IS NULL OR i.valid_to > days.day_end)
             GROUP BY days.day
             ORDER BY days.day
            """
        ),
        _range(start, end),
    ).all()
    return [(r.day, int(r.active)) for r in rows]


@dataclass(frozen=True)
class Churn:
    active_at_start: int
    churned: int


def churn(session: Session, *, start: date, end: date) -> Churn:
    """Of the subscriptions paying when the period began, how many were canceled by its end.

    Cohort churn: the numerator only counts subscriptions that are in the denominator, so the
    rate is always within [0, 1]. A subscription that starts and cancels inside the period is
    not churn of the starting base; it shows up in the next period's number instead."""
    row = session.execute(
        text(
            """
            WITH intervals AS (
                SELECT subscription_id,
                       to_status,
                       created_at AS valid_from,
                       LEAD(created_at) OVER (PARTITION BY subscription_id ORDER BY created_at, id) AS valid_to
                  FROM subscription_events
            ),
            bounds AS (
                SELECT CAST(:from_ts AS timestamptz) AS period_start,
                       CAST(:to_ts AS timestamptz)   AS period_end
            ),
            base AS (
                -- Paying at the instant the period starts.
                SELECT DISTINCT i.subscription_id
                  FROM intervals i, bounds b
                 WHERE i.to_status IN ('active', 'past_due')
                   AND i.valid_from <= b.period_start
                   AND (i.valid_to IS NULL OR i.valid_to > b.period_start)
            ),
            churned AS (
                SELECT DISTINCT e.subscription_id
                  FROM subscription_events e
                  JOIN base USING (subscription_id), bounds b
                 WHERE e.to_status = 'canceled'
                   AND e.created_at >= b.period_start
                   AND e.created_at <  b.period_end
            )
            SELECT (SELECT count(*) FROM base)    AS active_at_start,
                   (SELECT count(*) FROM churned) AS churned
            """
        ),
        _range(start, end),
    ).one()
    return Churn(int(row.active_at_start), int(row.churned))


@dataclass(frozen=True)
class RefundTotals:
    count: int
    total_cents: int


def refund_totals(session: Session, *, start: date, end: date) -> RefundTotals:
    row = session.execute(
        text(
            """
            SELECT count(*) AS n, coalesce(sum(amount_cents), 0) AS total_cents
              FROM refunds
             WHERE status = 'succeeded'
               AND created_at >= :from_ts
               AND created_at <  :to_ts
            """
        ),
        _range(start, end),
    ).one()
    return RefundTotals(int(row.n), int(row.total_cents))


@dataclass(frozen=True)
class ProductRevenue:
    rank: int
    product_id: int
    name: str
    units: int
    orders: int
    revenue_cents: int


def top_products(session: Session, *, start: date, end: date, limit: int) -> list[ProductRevenue]:
    """Products ranked by the line totals of paid orders in the period (what customers paid
    for that line: after discounts, including tax, so the lines add up to gross revenue).
    RANK() gives ties the same rank; the name is the product's current name."""
    rows = session.execute(
        text(
            """
            WITH lines AS (
                SELECT oi.product_id, oi.order_id, oi.quantity, oi.line_total_cents
                  FROM order_items oi
                  JOIN orders o ON o.id = oi.order_id
                 WHERE o.paid_at >= :from_ts
                   AND o.paid_at <  :to_ts
            ),
            per_product AS (
                SELECT product_id,
                       sum(quantity)            AS units,
                       count(DISTINCT order_id) AS orders,
                       sum(line_total_cents)    AS revenue_cents
                  FROM lines
                 GROUP BY product_id
            ),
            ranked AS (
                SELECT pp.*, RANK() OVER (ORDER BY pp.revenue_cents DESC) AS rank
                  FROM per_product pp
            )
            SELECT r.rank, r.product_id, p.name, r.units, r.orders, r.revenue_cents
              FROM ranked r
              JOIN products p ON p.id = r.product_id
             ORDER BY r.rank, r.product_id
             LIMIT :limit
            """
        ),
        {**_range(start, end), "limit": limit},
    ).all()
    return [
        ProductRevenue(int(r.rank), r.product_id, r.name, int(r.units), int(r.orders), int(r.revenue_cents))
        for r in rows
    ]


FUNNEL_STEPS = ("page_view", "add_to_cart", "checkout_started", "order_paid")


def funnel(session: Session, *, start: date, end: date) -> list[tuple[str, int]]:
    """Ordered funnel of unique visitors: page_view -> add_to_cart -> checkout_started ->
    order_paid, all within the period. A visitor reaches a step when they did it at or after
    the moment they reached the previous step, so each step is a subset of the one before and
    an add_to_cart that happened before the visitor's first page view doesn't count."""
    row = session.execute(
        text(
            """
            WITH scoped AS (
                SELECT visitor_id, name, occurred_at
                  FROM events
                 WHERE name IN ('page_view', 'add_to_cart', 'checkout_started', 'order_paid')
                   AND occurred_at >= :from_ts
                   AND occurred_at <  :to_ts
            ),
            -- Each step: the first time a visitor did it after reaching the previous step.
            viewed AS (
                SELECT visitor_id, min(occurred_at) AS at
                  FROM scoped WHERE name = 'page_view'
                 GROUP BY visitor_id
            ),
            carted AS (
                SELECT prev.visitor_id, min(e.occurred_at) AS at
                  FROM viewed prev
                  JOIN scoped e ON e.visitor_id = prev.visitor_id
                               AND e.name = 'add_to_cart' AND e.occurred_at >= prev.at
                 GROUP BY prev.visitor_id
            ),
            checked_out AS (
                SELECT prev.visitor_id, min(e.occurred_at) AS at
                  FROM carted prev
                  JOIN scoped e ON e.visitor_id = prev.visitor_id
                               AND e.name = 'checkout_started' AND e.occurred_at >= prev.at
                 GROUP BY prev.visitor_id
            ),
            paid AS (
                SELECT prev.visitor_id, min(e.occurred_at) AS at
                  FROM checked_out prev
                  JOIN scoped e ON e.visitor_id = prev.visitor_id
                               AND e.name = 'order_paid' AND e.occurred_at >= prev.at
                 GROUP BY prev.visitor_id
            )
            SELECT (SELECT count(*) FROM viewed)      AS page_view,
                   (SELECT count(*) FROM carted)      AS add_to_cart,
                   (SELECT count(*) FROM checked_out) AS checkout_started,
                   (SELECT count(*) FROM paid)        AS order_paid
            """
        ),
        _range(start, end),
    ).one()
    return [(step, int(getattr(row, step))) for step in FUNNEL_STEPS]
