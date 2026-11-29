"""Admin operations: order search and detail (with a merged timeline), customers (detail,
revoke sessions, grant a product), webhook events (replay), jobs (retry, stats) and the
audit log.

Reads return schema models directly. Every change writes an audit row in the same
transaction as the change and commits here.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import audit
from app.auth import sessions as auth_sessions
from app.errors import AppError, Conflict, NotFound
from app.jobs import queue
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories import admin_ops as repo
from app.repositories import orders as orders_repo
from app.schemas.admin_ops import (
    AdminAuditEntry,
    AdminCustomerDetail,
    AdminCustomerSummary,
    AdminJob,
    AdminJobDetail,
    AdminLicenseKey,
    AdminOrderDetail,
    AdminOrderItem,
    AdminOrderSummary,
    AdminPayment,
    AdminPaymentMethod,
    AdminRefund,
    AdminSession,
    AdminSubscription,
    AdminWebhookEvent,
    AdminWebhookEventDetail,
    CustomerRef,
    JobKindCounts,
    JobStats,
    JobStatusCounts,
    SessionsRevoked,
    TimelineEntry,
    WebhookReplay,
)
from app.schemas.common import Page
from app.services import fulfilment, idempotency

log = structlog.get_logger()

# Prices are USD-only (prices.currency CHECK), so customer totals are reported in USD.
CURRENCY = "USD"
RECENT_ORDERS = 20
REPLAY_ACTION = "webhook_event.replay"

# ---------------------------------------------------------------- cursors


def _invalid_cursor() -> AppError:
    return AppError("invalid_cursor", "The pagination cursor is invalid", field="after")


def _decode(after: str | None, tag: str, key: str) -> tuple[Any, int] | None:
    """A cursor is [tag, key, id]. `tag` names the list and sort it came from, so a cursor from
    another sort or list is rejected instead of silently skipping rows. `key` is "ts" (an
    ISO timestamp), "int" or "none" (id-only keyset)."""
    values = decode_cursor(after)
    if values is None:
        return None
    if len(values) != 3 or values[0] != tag or not isinstance(values[2], int) or isinstance(values[2], bool):
        raise _invalid_cursor()
    raw = values[1]
    if key == "ts":
        if not isinstance(raw, str):
            raise _invalid_cursor()
        try:
            value: Any = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise _invalid_cursor() from exc
    elif key == "int":
        if not isinstance(raw, int) or isinstance(raw, bool):
            raise _invalid_cursor()
        value = raw
    else:
        value = None
    return value, values[2]


def _page[M: BaseModel](
    rows: list[repo.Row], limit: int, build: Callable[[repo.Row], M], cursor: Callable[[repo.Row], str]
) -> Page[M]:
    """`rows` was fetched with limit + 1: the extra row only says there is a next page."""
    more = len(rows) > limit
    rows = rows[:limit]
    return Page[M](items=[build(r) for r in rows], next_cursor=cursor(rows[-1]) if more and rows else None)


def _utc(value: datetime | None) -> datetime | None:
    """Query datetimes without an offset are taken as UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _search(q: str | None) -> str | None:
    q = (q or "").strip()
    return q or None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


# ---------------------------------------------------------------- orders


def _order_summary(r: repo.Row) -> AdminOrderSummary:
    return AdminOrderSummary(
        id=r["id"],
        number=r["number"],
        kind=r["kind"],
        status=r["status"],
        currency=r["currency"],
        subtotal_cents=int(r["subtotal_cents"]),
        discount_cents=int(r["discount_cents"]),
        tax_cents=int(r["tax_cents"]),
        total_cents=int(r["total_cents"]),
        item_count=int(r["item_count"]),
        customer=CustomerRef(id=r["customer_id"], email=r["customer_email"], name=r["customer_name"]),
        created_at=r["created_at"],
        paid_at=r["paid_at"],
    )


def list_orders(
    session: Session,
    *,
    q: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    customer_id: int | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    sort: str = "created_at",
    direction: str = "desc",
    after: str | None = None,
    limit: int | None = None,
) -> Page[AdminOrderSummary]:
    """Search (number, customer email, customer name), filter and sort, keyset on (sort key, id).
    sort=relevance ranks search hits; it needs `q`."""
    q = _search(q)
    if sort == "relevance" and q is None:
        raise AppError("relevance_needs_query", "Sorting by relevance needs a search query", field="sort")
    tag = f"orders:{sort}:{direction}"
    cursor = _decode(after, tag, "ts" if sort == "created_at" else "int")
    n = clamp_limit(limit)
    rows = repo.search_orders(
        session,
        q=q,
        status=status,
        kind=kind,
        customer_id=customer_id,
        created_from=_utc(created_from),
        created_to=_utc(created_to),
        sort=sort,
        direction=direction,
        after=cursor,
        limit=n + 1,
    )

    def next_cursor(r: repo.Row) -> str:
        key = r["sort_key"]
        return encode_cursor(tag, key.isoformat() if isinstance(key, datetime) else int(key), r["id"])

    return _page(rows, n, _order_summary, next_cursor)


_TIMELINE_RANK = {"order": 0, "payment": 1, "refund": 2, "webhook": 3, "audit": 4}


def build_timeline(
    order: repo.Row,
    payments: list[repo.Row],
    refunds: list[repo.Row],
    audit_rows: list[repo.Row],
    webhook_rows: list[repo.Row],
) -> list[TimelineEntry]:
    """Merge every source into one list, oldest first. Ties (one transaction stamps several
    rows with the same time) keep a fixed source order, then id order."""
    entries: list[tuple[datetime, int, int, TimelineEntry]] = []

    def add(row_id: int, entry: TimelineEntry) -> None:
        entries.append((entry.at, _TIMELINE_RANK[entry.source], row_id, entry))

    add(
        order["id"],
        TimelineEntry(
            at=order["created_at"],
            source="order",
            action="order.created",
            entity_type="order",
            entity_id=order["id"],
            detail={"kind": order["kind"], "total_cents": int(order["total_cents"]), "currency": order["currency"]},
        ),
    )
    for p in payments:
        add(
            p["id"],
            TimelineEntry(
                at=p["created_at"],
                source="payment",
                action="payment.created",
                entity_type="payment",
                entity_id=p["id"],
                detail={
                    "provider": p["provider"],
                    "provider_payment_id": p["provider_payment_id"],
                    "amount_cents": int(p["amount_cents"]),
                    "currency": p["currency"],
                    "status": p["status"],
                },
            ),
        )
    for r in refunds:
        add(
            r["id"],
            TimelineEntry(
                at=r["created_at"],
                source="refund",
                action="refund.created",
                entity_type="refund",
                entity_id=r["id"],
                actor_id=r["created_by"],
                detail={
                    "payment_id": r["payment_id"],
                    "amount_cents": int(r["amount_cents"]),
                    "currency": r["currency"],
                    "reason": r["reason"],
                    "status": r["status"],
                },
            ),
        )
    for w in webhook_rows:
        add(
            w["id"],
            TimelineEntry(
                at=w["received_at"],
                source="webhook",
                action=w["type"],
                entity_type="webhook_event",
                entity_id=w["id"],
                detail={
                    "provider": w["provider"],
                    "event_id": w["event_id"],
                    "object_id": w["object_id"],
                    "processed_at": _iso(w["processed_at"]),
                    "attempts": w["attempts"],
                    "last_error": w["last_error"],
                },
            ),
        )
    for a in audit_rows:
        add(
            a["id"],
            TimelineEntry(
                at=a["created_at"],
                source="audit",
                action=a["action"],
                entity_type=a["entity_type"],
                entity_id=a["entity_id"],
                actor_id=a["actor_id"],
                actor_email=a["actor_email"],
                detail={"before": a["before"], "after": a["after"], "request_id": a["request_id"]},
            ),
        )
    entries.sort(key=lambda e: (e[0], e[1], e[2]))
    return [e[3] for e in entries]


def timeline_object_ids(payments: list[repo.Row], refunds: list[repo.Row], audit_rows: list[repo.Row]) -> list[str]:
    """The provider object ids whose webhook events belong on the order's timeline: its
    PaymentIntents (payment_intent.*), its refunds (refund.created/updated/failed carry the
    re_... id) and the charges a charge.refunded event was recorded against (the
    payment.refund_reported audit row keeps the charge id). All of these are looked up through
    webhook_events_object_id_idx."""
    ids: list[str] = [p["provider_payment_id"] for p in payments]
    ids += [r["provider_refund_id"] for r in refunds if r["provider_refund_id"]]
    for a in audit_rows:
        after = a["after"]
        if a["action"] == "payment.refund_reported" and isinstance(after, dict) and after.get("charge_id"):
            ids.append(str(after["charge_id"]))
    return list(dict.fromkeys(ids))


def get_order(session: Session, order_id: int) -> AdminOrderDetail:
    row = repo.order(session, order_id)
    if row is None:
        raise NotFound("order")
    payments = repo.order_payments(session, order_id)
    refunds = repo.order_refunds(session, order_id)
    audit_rows = repo.order_audit(session, order_id, [p["id"] for p in payments], [r["id"] for r in refunds])
    webhook_rows = repo.webhook_events_for_objects(session, timeline_object_ids(payments, refunds, audit_rows))
    summary = _order_summary(row)
    return AdminOrderDetail(
        **summary.model_dump(),
        billing_address=row["billing_address"],
        tax_detail=row["tax_detail"],
        discount_id=row["discount_id"],
        subscription_id=row["subscription_id"],
        items=[AdminOrderItem.model_validate(i) for i in repo.order_items(session, order_id)],
        payments=[AdminPayment.model_validate(p) for p in payments],
        refunds=[AdminRefund.model_validate(r) for r in refunds],
        license_keys=[AdminLicenseKey.model_validate(k) for k in repo.order_license_keys(session, order_id)],
        timeline=build_timeline(row, payments, refunds, audit_rows, webhook_rows),
    )


# ---------------------------------------------------------------- customers


def _customer_fields(r: repo.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "email": r["email"],
        "name": r["name"],
        "role": r["role"],
        "email_verified": bool(r["email_verified"]),
        "created_at": r["created_at"],
        "orders_count": int(r["orders_count"]),
        "total_spent_cents": int(r["total_spent_cents"]),
        "currency": CURRENCY,
    }


def list_customers(
    session: Session,
    *,
    q: str | None = None,
    role: str | None = None,
    after: str | None = None,
    limit: int | None = None,
) -> Page[AdminCustomerSummary]:
    tag = "customers"
    cursor = _decode(after, tag, "ts")
    n = clamp_limit(limit)
    rows = repo.search_customers(session, q=_search(q), role=role, after=cursor, limit=n + 1)
    return _page(
        rows,
        n,
        lambda r: AdminCustomerSummary(**_customer_fields(r)),
        lambda r: encode_cursor(tag, r["created_at"].isoformat(), r["id"]),
    )


def get_customer(session: Session, user_id: int, *, now: datetime) -> AdminCustomerDetail:
    row = repo.customer(session, user_id)
    if row is None:
        raise NotFound("customer")
    recent = list_orders(session, customer_id=user_id, limit=RECENT_ORDERS)
    return AdminCustomerDetail(
        **_customer_fields(row),
        stripe_customer_id=row["stripe_customer_id"],
        recent_orders=recent.items,
        subscriptions=[AdminSubscription.model_validate(s) for s in repo.customer_subscriptions(session, user_id)],
        active_sessions=[AdminSession.model_validate(s) for s in repo.active_sessions(session, user_id, now=now)],
        payment_methods=[AdminPaymentMethod.model_validate(m) for m in repo.payment_methods(session, user_id)],
    )


def revoke_sessions(session: Session, user_id: int, *, actor_id: int | None, now: datetime) -> SessionsRevoked:
    """Sign the customer out everywhere. Idempotent: a second call revokes 0."""
    if repo.customer(session, user_id, for_update=True) is None:
        raise NotFound("customer")
    revoked = auth_sessions.revoke_all_for_user(session, user_id, now=now)
    audit.record(
        session,
        action="customer.sessions_revoked",
        entity_type="user",
        entity_id=user_id,
        actor_id=actor_id,
        after={"revoked": revoked},
    )
    session.commit()
    log.info("admin.sessions_revoked", user_id=user_id, revoked=revoked)
    return SessionsRevoked(revoked=revoked)


def grant_product(
    session: Session,
    user_id: int,
    price_id: int,
    *,
    actor_id: int | None,
    actor_scope: str,
    now: datetime,
    idempotency_key: str | None = None,
) -> AdminOrderDetail:
    """Give a customer a product: a 0-total `redemption` order with an order_items snapshot,
    paid and fulfilled in one transaction (license keys, downloads, and, for a recurring
    price, the subscription an order.paid subscriber starts; a recurring grant that starts
    none is refused). Only an active price of an active product can be granted. With an
    Idempotency-Key, a retried request returns the same order instead of granting twice."""
    if idempotency_key is None:
        try:
            order_id = _grant(session, user_id, price_id, actor_id=actor_id, now=now)
        except BaseException:
            session.rollback()
            raise
        session.commit()
        return get_order(session, order_id)

    key = idempotency.validate_key(idempotency_key)
    started = idempotency.begin(
        session,
        scope=actor_scope,
        user_id=actor_id,
        endpoint="admin.grant",
        key=key,
        req_hash=idempotency.request_hash({"user_id": user_id, "price_id": price_id}),
        now=now,
    )
    if isinstance(started, idempotency.Replay):
        return get_order(session, int(started.body["order_id"]))
    try:
        order_id = _grant(session, user_id, price_id, actor_id=actor_id, now=now)
        if not idempotency.complete(session, started, 201, {"order_id": order_id}):
            # Another request with this key took the row over (this one outlived its lease)
            # and is granting too: roll this grant back so the key yields one order.
            raise Conflict("request_in_progress", "A request with this Idempotency-Key is still in progress")
        session.commit()
    except BaseException:
        idempotency.abandon(session, started)
        raise
    return get_order(session, order_id)


def _grant(session: Session, user_id: int, price_id: int, *, actor_id: int | None, now: datetime) -> int:
    # Locking the customer serializes concurrent grants to them, so the live-subscription
    # check below can't be raced.
    if repo.customer(session, user_id, for_update=True) is None:
        raise NotFound("customer")
    price = repo.price_for_grant(session, price_id)
    if price is None:
        raise NotFound("price")
    if not price["active"] or price["product_status"] != "active":
        raise Conflict("price_inactive", "This price or its product is no longer on sale", field="price_id")
    recurring = price["kind"] == "recurring"
    if recurring and repo.has_live_subscription(session, user_id, price["product_id"]):
        raise Conflict(
            "subscription_exists", "This customer already has a live subscription to this product", field="price_id"
        )
    order_id = repo.insert_redemption_order(session, user_id=user_id, currency=price["currency"])
    repo.insert_granted_item(session, order_id=order_id, price=price)
    order = orders_repo.lock(session, order_id)
    assert order is not None
    audit.record(
        session,
        action="customer.grant",
        entity_type="order",
        entity_id=order_id,
        actor_id=actor_id,
        after={
            "user_id": user_id,
            "price_id": price_id,
            "product_id": price["product_id"],
            "product_name": price["product_name"],
            "order_number": order.number,
        },
    )
    fulfilment.mark_order_paid(session, order, now=now, payment_id=None)
    if recurring and not repo.has_live_subscription(session, user_id, price["product_id"]):
        # The subscription comes from an order.paid subscriber (subscriptions track). Until one
        # starts it, a recurring grant would be a paid order that delivers nothing, so refuse
        # it; the caller's rollback undoes the order, audit row and receipt.
        raise Conflict(
            "recurring_grant_unsupported",
            "Granting a subscription is not available yet: nothing would start it",
            field="price_id",
        )
    log.info("admin.grant", user_id=user_id, price_id=price_id, order_id=order_id)
    return order_id


# ---------------------------------------------------------------- webhook events


def list_webhook_events(
    session: Session,
    *,
    type: str | None = None,
    status: str | None = None,
    provider: str | None = None,
    after: str | None = None,
    limit: int | None = None,
) -> Page[AdminWebhookEvent]:
    tag = "webhook_events"
    cursor = _decode(after, tag, "ts")
    n = clamp_limit(limit)
    rows = repo.list_webhook_events(session, type=type, status=status, provider=provider, after=cursor, limit=n + 1)
    return _page(
        rows,
        n,
        AdminWebhookEvent.model_validate,
        lambda r: encode_cursor(tag, r["received_at"].isoformat(), r["id"]),
    )


def get_webhook_event(session: Session, event_id: int) -> AdminWebhookEventDetail:
    row = repo.webhook_event(session, event_id)
    if row is None:
        raise NotFound("webhook_event")
    replays = repo.audit_count(session, action=REPLAY_ACTION, entity_type="webhook_event", entity_id=event_id)
    return AdminWebhookEventDetail(**row, replays=replays)


def replay_webhook_event(session: Session, event_id: int, *, actor_id: int | None) -> WebhookReplay:
    """Enqueue process_webhook for the event again. Processing is idempotent (an event already
    processed is skipped; state machines ignore repeated transitions), so replaying is safe
    however many times it happens. The event row lock numbers concurrent replays 1, 2, ..."""
    row = repo.webhook_event(session, event_id, for_update=True)
    if row is None:
        raise NotFound("webhook_event")
    n = repo.audit_count(session, action=REPLAY_ACTION, entity_type="webhook_event", entity_id=event_id) + 1
    dedupe_key = f"webhook-replay:{event_id}:{n}"
    job_id = queue.enqueue(session, "process_webhook", {"webhook_event_id": event_id}, dedupe_key=dedupe_key)
    if job_id is None:
        raise Conflict("replay_conflict", "This replay was already enqueued; try again")
    audit.record(
        session,
        action=REPLAY_ACTION,
        entity_type="webhook_event",
        entity_id=event_id,
        actor_id=actor_id,
        before={"status": row["status"], "attempts": row["attempts"], "last_error": row["last_error"]},
        after={"job_id": job_id, "replay": n, "dedupe_key": dedupe_key},
    )
    session.commit()
    log.info("admin.webhook_replay", webhook_event_id=event_id, job_id=job_id, replay=n)
    return WebhookReplay(webhook_event_id=event_id, job_id=job_id, replay=n, dedupe_key=dedupe_key)


# ---------------------------------------------------------------- jobs


def list_jobs(
    session: Session,
    *,
    status: str | None = None,
    kind: str | None = None,
    after: str | None = None,
    limit: int | None = None,
) -> Page[AdminJob]:
    tag = "jobs"
    cursor = _decode(after, tag, "none")
    n = clamp_limit(limit)
    rows = repo.list_jobs(session, status=status, kind=kind, after=cursor[1] if cursor else None, limit=n + 1)
    return _page(rows, n, AdminJob.model_validate, lambda r: encode_cursor(tag, None, r["id"]))


REDACTED = "[redacted]"
# Context keys of an email that can carry a bearer secret: reset-password and verify-email
# links embed the plaintext token, which only the recipient may see.
_SECRET_CONTEXT_KEYS = frozenset({"url", "token", "link"})


def redact_job_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The payload an admin may see. Admins (and the admin MCP token) can read every job, and
    reads are not audited, so a send_email job's links (which carry reset and verification
    tokens) are replaced. Every template's url is redacted, not only the token-bearing ones,
    so a new template can't leak by being left off a list."""
    if kind != "send_email" or not isinstance(payload.get("context"), dict):
        return payload
    context = {k: (REDACTED if k in _SECRET_CONTEXT_KEYS else v) for k, v in payload["context"].items()}
    return {**payload, "context": context}


def get_job(session: Session, job_id: int) -> AdminJobDetail:
    row = repo.job(session, job_id)
    if row is None:
        raise NotFound("job")
    return AdminJobDetail.model_validate({**row, "payload": redact_job_payload(row["kind"], row["payload"])})


def retry_job(session: Session, job_id: int, *, actor_id: int | None) -> AdminJobDetail:
    """Put a dead (or failed) job back in the queue with a fresh attempt budget."""
    row = repo.job(session, job_id, for_update=True)
    if row is None:
        raise NotFound("job")
    if not queue.retry_dead(session, job_id):
        raise Conflict("job_not_retryable", f"Only dead or failed jobs can be retried; this one is {row['status']}")
    audit.record(
        session,
        action="job.retry",
        entity_type="job",
        entity_id=job_id,
        actor_id=actor_id,
        before={"status": row["status"], "attempts": row["attempts"], "last_error": row["last_error"]},
        after={"status": "queued", "attempts": 0},
    )
    session.commit()
    log.info("admin.job_retry", job_id=job_id, kind=row["kind"])
    return get_job(session, job_id)


def job_stats(session: Session, *, now: datetime) -> JobStats:
    by_status: dict[str, int] = {}
    by_kind: dict[str, dict[str, int]] = {}
    for r in repo.job_counts(session):
        by_status[r["status"]] = by_status.get(r["status"], 0) + int(r["n"])
        by_kind.setdefault(r["kind"], {})[r["status"]] = int(r["n"])
    oldest = repo.oldest_ready_job(session, now=now)
    return JobStats(
        total=sum(by_status.values()),
        by_status=JobStatusCounts(**by_status),
        by_kind=[
            JobKindCounts(kind=kind, total=sum(counts.values()), counts=JobStatusCounts(**counts))
            for kind, counts in sorted(by_kind.items())
        ],
        oldest_queued_job_id=oldest["id"] if oldest else None,
        oldest_queued_age_seconds=max(0, int((now - oldest["run_at"]).total_seconds())) if oldest else None,
    )


# ---------------------------------------------------------------- audit log


def list_audit(
    session: Session,
    *,
    actor_id: int | None = None,
    entity_type: str | None = None,
    entity_id: int | None = None,
    action: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    after: str | None = None,
    limit: int | None = None,
) -> Page[AdminAuditEntry]:
    tag = "audit"
    cursor = _decode(after, tag, "ts")
    n = clamp_limit(limit)
    rows = repo.list_audit(
        session,
        actor_id=actor_id,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        created_from=_utc(created_from),
        created_to=_utc(created_to),
        after=cursor,
        limit=n + 1,
    )
    return _page(
        rows, n, AdminAuditEntry.model_validate, lambda r: encode_cursor(tag, r["created_at"].isoformat(), r["id"])
    )
