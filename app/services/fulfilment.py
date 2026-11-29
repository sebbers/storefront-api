"""Paying an order and delivering it: license keys, discount redemption, receipt.

`mark_order_paid` runs inside the caller's transaction (the webhook job, or checkout for a $0
order) with the order row already locked. It is idempotent: if the order is already paid the
state machine returns the same status and nothing else happens, so a redelivered webhook or a
rerun job never assigns keys or sends a receipt twice (C1, C7).

The same function pays orders outside the webhook flow (app/events.py): renewal and usage
invoice orders charged off-session by the subscriptions and usage tracks. It is kind-aware:

- checkout:   discount redemption, license keys, checkout receipt
- redemption: license keys, receipt (a redeem code is the "payment")
- renewal, invoice: only the state transition, the audit row and "order.paid". They deliver
  no new keys (the subscription's keys came with its first order), redeem no discount code
  (discount periods are the renewal engine's business) and get no checkout receipt: their
  tracks send renewal_receipt / invoice emails from their own "order.paid" handling.

Fulfilment never fails a paid order (SPEC "One-time checkout" step 5): if the key pool runs
out, the order is still paid, the items without keys are listed in a `license_key_shortage`
job that alerts the admin, and the customer's receipt says the keys are on their way.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.config import get_settings
from app.domain import order_state
from app.emails import enqueue_email
from app.events import emit
from app.jobs.queue import enqueue
from app.repositories import license_keys as keys_repo
from app.repositories import orders as orders_repo
from app.repositories.orders import Order, OrderItem
from app.services import discounts

log = structlog.get_logger()


@dataclass(frozen=True)
class Shortage:
    order_item_id: int
    product_id: int
    product_name: str
    missing: int


@dataclass(frozen=True)
class Fulfilment:
    keys: dict[int, list[str]]  # order_item_id -> keys
    shortages: list[Shortage]


# Which order kinds get what when they are paid.
DELIVERS_KEYS: frozenset[str] = frozenset({"checkout", "redemption"})
REDEEMS_DISCOUNT: frozenset[str] = frozenset({"checkout"})
SENDS_RECEIPT: frozenset[str] = frozenset({"checkout", "redemption"})


def mark_order_paid(session: Session, order: Order, *, now: datetime, payment_id: int | None) -> bool:
    """Move a locked order to paid and fulfil it. Returns False if it was already paid (or
    refunded since), in which case nothing else happens: safe to call again for the same
    payment, e.g. when a webhook arrives after an off-session charge was recorded.

    The row is (re)locked and re-read here, so a caller holding a stale copy of the order
    (read before another transaction paid it) can't pay it twice."""
    locked = orders_repo.lock(session, order.id)
    if locked is None:
        raise LookupError(f"order {order.id} not found")
    order = locked
    status: order_state.OrderStatus = order.status  # type: ignore[assignment]
    if status == "failed":
        status = order_state.next_status(status, "retry")  # a new attempt on the same order
    new_status = order_state.next_status(status, "payment_succeeded")
    if new_status == order.status:
        log.info("order.paid_ignored", order_id=order.id, status=order.status)
        return False

    orders_repo.set_status(session, order.id, new_status, paid_at=now, now=now)
    audit.record(
        session,
        action="order.paid",
        entity_type="order",
        entity_id=order.id,
        before={"status": order.status},
        after={"status": new_status, "paid_at": now, "payment_id": payment_id, "total_cents": order.total_cents},
    )
    log.info("order.status", order_id=order.id, from_status=order.status, to_status=new_status)

    if (
        order.kind in REDEEMS_DISCOUNT
        and order.discount_id is not None
        and not discounts.record_redemption(
            session, discount_id=order.discount_id, user_id=order.user_id, order_id=order.id
        )
    ):
        log.warning("discount.cap_reached_after_payment", order_id=order.id, discount_id=order.discount_id)

    items = orders_repo.items(session, order.id)
    result = assign_license_keys(session, items, now=now) if order.kind in DELIVERS_KEYS else Fulfilment({}, [])
    if result.shortages:
        enqueue(
            session,
            "license_key_shortage",
            {
                "order_id": order.id,
                "order_number": order.number,
                "items": [s.__dict__ for s in result.shortages],
            },
            dedupe_key=f"license_key_shortage:{order.id}",
        )
        log.warning("license_keys.shortage", order_id=order.id, missing=sum(s.missing for s in result.shortages))

    emit(session, "order.paid", order_id=order.id, user_id=order.user_id)
    if order.kind in SENDS_RECEIPT:
        _enqueue_receipt(session, order, items, result)
    return True


def assign_license_keys(session: Session, items: list[OrderItem], *, now: datetime) -> Fulfilment:
    """Take keys from the pool for every license-delivering item: `quantity` keys per item,
    minus any it already has (so a rerun tops up rather than doubling). SKIP LOCKED means a
    concurrent buyer's locked key is skipped, never waited on or taken twice (C3)."""
    keys: dict[int, list[str]] = {}
    shortages: list[Shortage] = []
    for item in items:
        if not item.delivers_license_key:
            continue
        need = item.quantity - keys_repo.assigned_count(session, item.id)
        if need <= 0:
            continue
        claimed = keys_repo.claim_free(session, item.product_id, need)
        keys[item.id] = [keys_repo.assign(session, key_id, item.id, now=now) for key_id in claimed]
        if len(claimed) < need:
            shortages.append(Shortage(item.id, item.product_id, item.product_name, need - len(claimed)))
    return Fulfilment(keys, shortages)


def _enqueue_receipt(session: Session, order: Order, items: list[OrderItem], result: Fulfilment) -> None:
    contact = orders_repo.contact(session, order.user_id)
    assigned = keys_repo.for_order(session, order.id)
    names = {i.id: i.product_name for i in items}
    downloads = {i.product_name: i.download_url for i in items if i.download_url}
    context: dict[str, Any] = {
        "order_number": order.number,
        "kind": order.kind,
        "customer_name": contact.name,
        "currency": order.currency,
        "items": [
            {"product_name": i.product_name, "quantity": i.quantity, "line_total_cents": i.line_total_cents}
            for i in items
        ],
        "subtotal_cents": order.subtotal_cents,
        "discount_cents": order.discount_cents,
        "tax_cents": order.tax_cents,
        "total_cents": order.total_cents,
        "license_keys": [{"product_name": names.get(k.order_item_id, ""), "key": k.key} for k in assigned],
        "downloads": [{"product_name": name, "url": url} for name, url in downloads.items()],
        "keys_pending": bool(result.shortages),
        "order_url": f"{get_settings().app_url}/account/orders/{order.number}",
    }
    enqueue_email(session, to=contact.email, template="receipt", context=context, dedupe_key=f"receipt:{order.id}")


def alert_shortage(session: Session, payload: dict[str, Any]) -> int:
    """The license_key_shortage job: email every admin. Returns how many alerts were queued."""
    admins = keys_repo.admin_emails(session)
    if not admins:
        log.error("license_keys.shortage_no_admin", order_id=payload.get("order_id"))
        return 0
    context = {
        "order_number": payload["order_number"],
        "items": payload["items"],
        "admin_url": f"{get_settings().app_url}/admin/orders/{payload['order_number']}",
    }
    for email in admins:
        enqueue_email(
            session,
            to=email,
            template="license_key_shortage",
            context=context,
            dedupe_key=f"license_key_shortage:{payload['order_id']}:{email}",
        )
    return len(admins)
