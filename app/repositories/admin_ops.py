"""Read models for the admin console (orders, customers, webhook events, jobs, audit log) and
the inserts for a manual grant. SQL only; rows come back as plain dicts.

Dynamic SQL here is assembled only from fixed fragments chosen by whitelisted keys (a sort
column, a comparison direction, which filters are present). Every value is a bound parameter.
Filters that are absent are left out of the statement rather than written as
`(:x IS NULL OR ...)`, so a cached generic plan can't hide an index (see
docs/decisions/0003-admin-order-search.md).
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

Row = dict[str, Any]


def like_escape(q: str) -> str:
    """Escape LIKE wildcards so a search for "50%_off" matches those characters literally."""
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _rows(session: Session, sql: str, params: dict[str, Any]) -> list[Row]:
    return [dict(r._mapping) for r in session.execute(text(sql), params).all()]


def _row(session: Session, sql: str, params: dict[str, Any]) -> Row | None:
    r = session.execute(text(sql), params).one_or_none()
    return dict(r._mapping) if r is not None else None


def _keyset(key_expr: str, id_col: str, direction: str, cast: str) -> str:
    """The row comparison that continues after the cursor's (key, id)."""
    op = "<" if direction == "desc" else ">"
    return f"({key_expr}, {id_col}) {op} (CAST(:after_key AS {cast}), :after_id)"


# ---------------------------------------------------------------- order search

_ORDER_SUMMARY_COLS = """
    o.id, o.number, o.kind, o.status, o.currency, o.subtotal_cents, o.discount_cents,
    o.tax_cents, o.total_cents, o.created_at, o.paid_at,
    u.id AS customer_id, u.email::text AS customer_email, u.name AS customer_name,
    (SELECT coalesce(sum(oi.quantity), 0) FROM order_items oi WHERE oi.order_id = o.id) AS item_count
"""

# Which orders match a search: a substring of the number, email or name, or a fuzzy match on
# the name (trigram similarity or word similarity, for typos in people's names). Emails and
# numbers are substring-only: fuzzy matching on them matches on the shared domain or the
# "SF-" prefix and floods the results. Each arm can use a trigram GIN index on its own: the number
# arm orders_number_trgm_idx, the customer arm users_email_trgm_idx / users_name_trgm_idx
# (BitmapOr) and then orders_user_created_id_idx. A single WHERE with OR across the join could not.
_ORDER_MATCH = """
    o.id IN (
        SELECT id FROM orders WHERE number ILIKE :contains ESCAPE '\\'
        UNION
        SELECT mo.id FROM orders mo
         WHERE mo.user_id IN (
            SELECT mu.id FROM users mu
             WHERE mu.email::text ILIKE :contains ESCAPE '\\'
                OR mu.name ILIKE :contains ESCAPE '\\'
                OR mu.name % :q
                OR :q <% mu.name)
    )
"""

# Relevance: an exact number or email beats a prefix beats a substring beats a fuzzy match;
# within a tier, closer trigram similarity wins (capped below one tier). An integer, so the
# keyset cursor compares exactly.
_RELEVANCE = """
    ((CASE WHEN o.number ILIKE :exact ESCAPE '\\' OR u.email::text ILIKE :exact ESCAPE '\\' THEN 3000
           WHEN o.number ILIKE :prefix ESCAPE '\\' OR u.email::text ILIKE :prefix ESCAPE '\\'
                OR u.name ILIKE :prefix ESCAPE '\\' THEN 2000
           WHEN o.number ILIKE :contains ESCAPE '\\' OR u.email::text ILIKE :contains ESCAPE '\\'
                OR u.name ILIKE :contains ESCAPE '\\' THEN 1000
           ELSE 0 END)
     + round(greatest(similarity(o.number, :q), similarity(u.email::text, :q), similarity(u.name, :q),
                      word_similarity(:q, u.name)) * 999))::bigint
"""

# sort -> (key expression, SQL type of the cursor's key)
_ORDER_SORTS: dict[str, tuple[str, str]] = {
    "created_at": ("o.created_at", "timestamptz"),
    "total": ("o.total_cents", "bigint"),
    "relevance": (_RELEVANCE, "bigint"),
}


def search_orders(
    session: Session,
    *,
    q: str | None,
    status: str | None,
    kind: str | None,
    customer_id: int | None,
    created_from: datetime | None,
    created_to: datetime | None,
    sort: str,
    direction: str,
    after: tuple[Any, int] | None,
    limit: int,
) -> list[Row]:
    """One page of orders with their customer. Each row has `sort_key` for the next cursor."""
    key_expr, cast = _ORDER_SORTS[sort]
    if sort == "relevance" and not q:
        raise ValueError("relevance needs a search")
    dir_sql = "DESC" if direction == "desc" else "ASC"
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": limit}
    if q:
        escaped = like_escape(q)
        params.update(q=q, exact=escaped, prefix=f"{escaped}%", contains=f"%{escaped}%")
        clauses.append(_ORDER_MATCH)
    if status is not None:
        clauses.append("o.status = :status")
        params["status"] = status
    if kind is not None:
        clauses.append("o.kind = :kind")
        params["kind"] = kind
    if customer_id is not None:
        clauses.append("o.user_id = :customer_id")
        params["customer_id"] = customer_id
    if created_from is not None:
        clauses.append("o.created_at >= :created_from")
        params["created_from"] = created_from
    if created_to is not None:
        clauses.append("o.created_at < :created_to")
        params["created_to"] = created_to
    if after is not None:
        clauses.append(_keyset(key_expr, "o.id", direction, cast))
        params.update(after_key=after[0], after_id=after[1])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT {_ORDER_SUMMARY_COLS}, {key_expr} AS sort_key
          FROM orders o
          JOIN users u ON u.id = o.user_id
         {where}
         ORDER BY {key_expr} {dir_sql}, o.id {dir_sql}
         LIMIT :limit
    """
    return _rows(session, sql, params)


# ---------------------------------------------------------------- order detail


def order(session: Session, order_id: int) -> Row | None:
    return _row(
        session,
        f"""
        SELECT {_ORDER_SUMMARY_COLS}, o.billing_address, o.tax_detail, o.discount_id, o.subscription_id
          FROM orders o JOIN users u ON u.id = o.user_id
         WHERE o.id = :id
        """,
        {"id": order_id},
    )


def order_items(session: Session, order_id: int) -> list[Row]:
    """The snapshots as stored on the order (never re-read from the catalog: C9)."""
    return _rows(
        session,
        """
        SELECT id, product_id, price_id, product_name, price_kind, unit_amount_cents, quantity,
               discount_cents, tax_cents, tax_rate_bps, tax_jurisdiction, line_total_cents,
               delivers_license_key, download_url
          FROM order_items WHERE order_id = :id ORDER BY id
        """,
        {"id": order_id},
    )


def order_payments(session: Session, order_id: int) -> list[Row]:
    return _rows(
        session,
        """
        SELECT id, provider, provider_payment_id, amount_cents, currency, status, failure_code,
               failure_message, created_at, updated_at
          FROM payments WHERE order_id = :id ORDER BY id
        """,
        {"id": order_id},
    )


def order_refunds(session: Session, order_id: int) -> list[Row]:
    return _rows(
        session,
        """
        SELECT r.id, r.payment_id, r.amount_cents, p.currency, r.reason, r.status, r.provider_refund_id,
               r.failure_message, r.created_by, r.created_at, r.updated_at
          FROM refunds r JOIN payments p ON p.id = r.payment_id
         WHERE p.order_id = :id
         ORDER BY r.id
        """,
        {"id": order_id},
    )


def order_license_keys(session: Session, order_id: int) -> list[Row]:
    """Every key ever assigned to the order's items, revoked ones included."""
    return _rows(
        session,
        """
        SELECT lk.id, lk.order_item_id, lk.product_id, lk.key, lk.assigned_at, lk.revoked_at
          FROM license_keys lk JOIN order_items oi ON oi.id = lk.order_item_id
         WHERE oi.order_id = :id
         ORDER BY lk.order_item_id, lk.id
        """,
        {"id": order_id},
    )


def order_audit(session: Session, order_id: int, payment_ids: Sequence[int], refund_ids: Sequence[int]) -> list[Row]:
    """Audit rows about the order, its payments and its refunds (BitmapOr over
    audit_log_entity_idx)."""
    return _rows(
        session,
        """
        SELECT a.id, a.actor_id, au.email::text AS actor_email, a.action, a.entity_type, a.entity_id,
               a.before, a.after, a.request_id, a.created_at
          FROM audit_log a LEFT JOIN users au ON au.id = a.actor_id
         WHERE (a.entity_type = 'order' AND a.entity_id = :oid)
            OR (a.entity_type = 'payment' AND a.entity_id = ANY(:pids))
            OR (a.entity_type = 'refund' AND a.entity_id = ANY(:rids))
         ORDER BY a.created_at, a.id
        """,
        {"oid": order_id, "pids": list(payment_ids), "rids": list(refund_ids)},
    )


def webhook_events_for_objects(session: Session, object_ids: Sequence[str]) -> list[Row]:
    """Provider events whose data.object.id is one of `object_ids` (the order's PaymentIntent,
    refund and refunded-charge ids), via webhook_events_object_id_idx."""
    if not object_ids:
        return []
    return _rows(
        session,
        """
        SELECT id, provider, event_id, type, received_at, processed_at, attempts, last_error,
               payload->'data'->'object'->>'id' AS object_id
          FROM webhook_events
         WHERE payload->'data'->'object'->>'id' = ANY(:ids)
         ORDER BY received_at, id
        """,
        {"ids": list(object_ids)},
    )


# ---------------------------------------------------------------- customers

_CUSTOMER_COLS = """
    u.id, u.email::text AS email, u.name, u.role, u.email_verified_at IS NOT NULL AS email_verified,
    u.created_at, u.stripe_customer_id,
    (SELECT count(*) FROM orders o WHERE o.user_id = u.id) AS orders_count,
    (SELECT coalesce(sum(o.total_cents), 0) FROM orders o WHERE o.user_id = u.id AND o.paid_at IS NOT NULL)
    - (SELECT coalesce(sum(r.amount_cents), 0)
         FROM refunds r JOIN payments p ON p.id = r.payment_id JOIN orders o ON o.id = p.order_id
        WHERE o.user_id = u.id AND r.status = 'succeeded') AS total_spent_cents
"""


def search_customers(
    session: Session, *, q: str | None, role: str | None, after: tuple[Any, int] | None, limit: int
) -> list[Row]:
    """Newest first, keyset on (created_at, id). The aggregates run per row of the page only."""
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": limit}
    if q:
        params.update(q=q, contains=f"%{like_escape(q)}%")
        clauses.append(
            "(u.email::text ILIKE :contains ESCAPE '\\' OR u.name ILIKE :contains ESCAPE '\\'"
            " OR u.name % :q OR :q <% u.name)"
        )
    if role is not None:
        clauses.append("u.role = :role")
        params["role"] = role
    if after is not None:
        clauses.append(_keyset("u.created_at", "u.id", "desc", "timestamptz"))
        params.update(after_key=after[0], after_id=after[1])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _rows(
        session,
        f"""
        SELECT {_CUSTOMER_COLS}
          FROM users u
         {where}
         ORDER BY u.created_at DESC, u.id DESC
         LIMIT :limit
        """,
        params,
    )


def customer(session: Session, user_id: int, *, for_update: bool = False) -> Row | None:
    lock = "FOR UPDATE OF u" if for_update else ""
    return _row(session, f"SELECT {_CUSTOMER_COLS} FROM users u WHERE u.id = :id {lock}", {"id": user_id})


def customer_subscriptions(session: Session, user_id: int) -> list[Row]:
    return _rows(
        session,
        """
        SELECT s.id, s.product_id, p.name AS product_name, s.price_id, s.quantity, s.status,
               s.current_period_start, s.current_period_end, s.cancel_at_period_end, s.canceled_at,
               s.ended_at, s.created_at
          FROM subscriptions s JOIN products p ON p.id = s.product_id
         WHERE s.user_id = :uid
         ORDER BY s.created_at DESC, s.id DESC
        """,
        {"uid": user_id},
    )


def active_sessions(session: Session, user_id: int, *, now: datetime) -> list[Row]:
    return _rows(
        session,
        """
        SELECT id, created_at, last_seen_at, expires_at, host(ip) AS ip, user_agent
          FROM sessions
         WHERE user_id = :uid AND revoked_at IS NULL AND expires_at > :now
         ORDER BY last_seen_at DESC, id DESC
        """,
        {"uid": user_id, "now": now},
    )


def payment_methods(session: Session, user_id: int) -> list[Row]:
    return _rows(
        session,
        """
        SELECT id, provider, brand, last4, exp_month, exp_year, is_default, created_at
          FROM payment_methods
         WHERE user_id = :uid AND detached_at IS NULL
         ORDER BY is_default DESC, created_at DESC, id DESC
        """,
        {"uid": user_id},
    )


# ---------------------------------------------------------------- grant


def price_for_grant(session: Session, price_id: int) -> Row | None:
    return _row(
        session,
        """
        SELECT pr.id AS price_id, pr.kind, pr.active, pr.currency, p.id AS product_id, p.name AS product_name,
               p.status AS product_status, p.delivers_license_key, p.download_url
          FROM prices pr JOIN products p ON p.id = pr.product_id
         WHERE pr.id = :id
        """,
        {"id": price_id},
    )


def has_live_subscription(session: Session, user_id: int, product_id: int) -> bool:
    return (
        session.execute(
            text(
                "SELECT 1 FROM subscriptions WHERE user_id = :uid AND product_id = :pid"
                " AND status IN ('trialing', 'active', 'past_due')"
            ),
            {"uid": user_id, "pid": product_id},
        ).first()
        is not None
    )


def insert_redemption_order(session: Session, *, user_id: int, currency: str) -> int:
    """A 0-total `redemption` order (CHECK total = subtotal - discount + tax holds at 0)."""
    return int(
        session.execute(
            text(
                """
                INSERT INTO orders (user_id, kind, currency, subtotal_cents, discount_cents, tax_cents, total_cents)
                VALUES (:uid, 'redemption', :currency, 0, 0, 0, 0)
                RETURNING id
                """
            ),
            {"uid": user_id, "currency": currency},
        ).scalar_one()
    )


def insert_granted_item(session: Session, *, order_id: int, price: Row) -> int:
    """The same snapshot columns checkout writes, at a unit amount of 0 (nothing was charged)."""
    return int(
        session.execute(
            text(
                """
                INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,
                                         unit_amount_cents, quantity, discount_cents, tax_cents,
                                         tax_rate_bps, tax_jurisdiction, line_total_cents,
                                         delivers_license_key, download_url)
                VALUES (:oid, :product_id, :price_id, :name, :kind, 0, 1, 0, 0, NULL, NULL, 0, :lic, :dl)
                RETURNING id
                """
            ),
            {
                "oid": order_id,
                "product_id": price["product_id"],
                "price_id": price["price_id"],
                "name": price["product_name"],
                "kind": price["kind"],
                "lic": price["delivers_license_key"],
                "dl": price["download_url"],
            },
        ).scalar_one()
    )


# ---------------------------------------------------------------- webhook events

_WEBHOOK_STATUS = """
    CASE WHEN w.processed_at IS NOT NULL THEN 'processed'
         WHEN w.last_error IS NOT NULL THEN 'failed'
         ELSE 'pending' END
"""
_WEBHOOK_STATUS_FILTER = {
    "processed": "w.processed_at IS NOT NULL",
    "failed": "w.processed_at IS NULL AND w.last_error IS NOT NULL",
    "pending": "w.processed_at IS NULL AND w.last_error IS NULL",
}
_WEBHOOK_COLS = f"""
    w.id, w.provider, w.event_id, w.type, {_WEBHOOK_STATUS} AS status,
    w.payload->'data'->'object'->>'id' AS object_id, w.received_at, w.processed_at, w.attempts, w.last_error
"""


def list_webhook_events(
    session: Session,
    *,
    type: str | None,
    status: str | None,
    provider: str | None,
    after: tuple[Any, int] | None,
    limit: int,
) -> list[Row]:
    """Newest first, keyset on (received_at, id)."""
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": limit}
    if type is not None:
        clauses.append("w.type = :type")
        params["type"] = type
    if status is not None:
        clauses.append(_WEBHOOK_STATUS_FILTER[status])
    if provider is not None:
        clauses.append("w.provider = :provider")
        params["provider"] = provider
    if after is not None:
        clauses.append(_keyset("w.received_at", "w.id", "desc", "timestamptz"))
        params.update(after_key=after[0], after_id=after[1])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _rows(
        session,
        f"SELECT {_WEBHOOK_COLS} FROM webhook_events w {where} ORDER BY w.received_at DESC, w.id DESC LIMIT :limit",
        params,
    )


def webhook_event(session: Session, event_id: int, *, for_update: bool = False) -> Row | None:
    lock = "FOR UPDATE" if for_update else ""
    return _row(
        session, f"SELECT {_WEBHOOK_COLS}, w.payload FROM webhook_events w WHERE w.id = :id {lock}", {"id": event_id}
    )


def audit_count(session: Session, *, action: str, entity_type: str, entity_id: int) -> int:
    return int(
        session.execute(
            text("SELECT count(*) FROM audit_log WHERE entity_type = :etype AND entity_id = :eid AND action = :action"),
            {"etype": entity_type, "eid": entity_id, "action": action},
        ).scalar_one()
    )


# ---------------------------------------------------------------- jobs

_JOB_COLS = """
    id, kind, status, dedupe_key, run_at, attempts, max_attempts, locked_by, locked_until,
    last_error, request_id, created_at, updated_at, finished_at
"""


def list_jobs(session: Session, *, status: str | None, kind: str | None, after: int | None, limit: int) -> list[Row]:
    """Newest first, keyset on id (identity order is creation order)."""
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": limit}
    if status is not None:
        clauses.append("status = :status")
        params["status"] = status
    if kind is not None:
        clauses.append("kind = :kind")
        params["kind"] = kind
    if after is not None:
        clauses.append("id < :after_id")
        params["after_id"] = after
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _rows(session, f"SELECT {_JOB_COLS} FROM jobs {where} ORDER BY id DESC LIMIT :limit", params)


def job(session: Session, job_id: int, *, for_update: bool = False) -> Row | None:
    lock = "FOR UPDATE" if for_update else ""
    return _row(session, f"SELECT {_JOB_COLS}, payload FROM jobs WHERE id = :id {lock}", {"id": job_id})


def job_counts(session: Session) -> list[Row]:
    return _rows(
        session, "SELECT kind, status, count(*) AS n FROM jobs GROUP BY kind, status ORDER BY kind, status", {}
    )


def oldest_ready_job(session: Session, *, now: datetime) -> Row | None:
    """The queued job that has been due the longest (jobs_ready_idx)."""
    return _row(
        session,
        "SELECT id, run_at FROM jobs WHERE status = 'queued' AND run_at <= :now ORDER BY run_at, id LIMIT 1",
        {"now": now},
    )


# ---------------------------------------------------------------- audit log


def list_audit(
    session: Session,
    *,
    actor_id: int | None,
    entity_type: str | None,
    entity_id: int | None,
    action: str | None,
    created_from: datetime | None,
    created_to: datetime | None,
    after: tuple[Any, int] | None,
    limit: int,
) -> list[Row]:
    """Newest first, keyset on (created_at, id)."""
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": limit}
    if actor_id is not None:
        clauses.append("a.actor_id = :actor_id")
        params["actor_id"] = actor_id
    if entity_type is not None:
        clauses.append("a.entity_type = :entity_type")
        params["entity_type"] = entity_type
    if entity_id is not None:
        clauses.append("a.entity_id = :entity_id")
        params["entity_id"] = entity_id
    if action is not None:
        clauses.append("a.action = :action")
        params["action"] = action
    if created_from is not None:
        clauses.append("a.created_at >= :created_from")
        params["created_from"] = created_from
    if created_to is not None:
        clauses.append("a.created_at < :created_to")
        params["created_to"] = created_to
    if after is not None:
        clauses.append(_keyset("a.created_at", "a.id", "desc", "timestamptz"))
        params.update(after_key=after[0], after_id=after[1])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _rows(
        session,
        f"""
        SELECT a.id, a.actor_id, au.email::text AS actor_email, a.action, a.entity_type, a.entity_id,
               a.before, a.after, a.request_id, a.created_at
          FROM audit_log a LEFT JOIN users au ON au.id = a.actor_id
         {where}
         ORDER BY a.created_at DESC, a.id DESC
         LIMIT :limit
        """,
        params,
    )
