"""Tracking events: anonymous visitor ids, client events, and the server-side hooks that link
visitors to users on login and record paid orders."""

import re
import secrets
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.orm import Session

from app.repositories import analytics as repo

log = structlog.get_logger()

VISITOR_COOKIE = "sf_vid"
VISITOR_COOKIE_MAX_AGE = 365 * 24 * 3600  # one year
_VISITOR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def new_visitor_id() -> str:
    """128 random bits, URL-safe. Not a secret (the cookie is readable by JS), just unique."""
    return secrets.token_urlsafe(16)


def is_valid_visitor_id(value: str | None) -> bool:
    return bool(value) and _VISITOR_ID_RE.match(value or "") is not None


def record_events(
    session: Session,
    *,
    visitor_id: str,
    user_id: int | None,
    events: Sequence[tuple[str, dict[str, Any]]],
    now: datetime,
) -> int:
    """Store client events and commit. Timestamps are the server's clock: client clocks lie."""
    count = repo.insert_events(
        session,
        visitor_id=visitor_id,
        user_id=user_id,
        events=[repo.NewEvent(name, props) for name, props in events],
        occurred_at=now,
    )
    session.commit()
    return count


def link_visitor(session: Session, *, visitor_id: str | None, user_id: int) -> None:
    """Called inside the login transaction. No commit: the caller owns it."""
    if not is_valid_visitor_id(visitor_id):
        return
    assert visitor_id is not None
    assignments, events = repo.link_visitor_to_user(session, visitor_id=visitor_id, user_id=user_id)
    log.info("analytics.visitor_linked", user_id=user_id, assignments=assignments, events=events)


# Only orders a visitor chose to place on the site are conversions. Renewals and invoices are
# charged automatically, and redemptions are 0-cent grants or reseller codes.
CONVERSION_ORDER_KINDS = frozenset({"checkout"})


def record_order_paid(session: Session, *, order_id: int) -> bool:
    """Called inside the transaction that marks the order paid. Attaches the event to the
    visitor the buyer started checkout from, so the funnel and experiment conversions can find
    it; a buyer with no tracked checkout (API client, script) gets a per-user placeholder
    visitor id, and experiments still credit them through user_id.

    The event is stamped with the order's paid_at, which is also what makes a redelivery a
    duplicate, so an order without paid_at (not paid in this transaction's view) records
    nothing. Returns whether an event was written."""
    order = repo.get_order_for_event(session, order_id)
    if order is None:
        log.warning("analytics.order_paid_unknown_order", order_id=order_id)
        return False
    if order.kind not in CONVERSION_ORDER_KINDS:
        return False
    if order.paid_at is None:
        log.warning("analytics.order_paid_without_paid_at", order_id=order_id)
        return False
    visitor_id = (
        repo.checkout_visitor_for_user(session, user_id=order.user_id, paid_at=order.paid_at) or f"user-{order.user_id}"
    )
    return repo.insert_order_paid_event(
        session,
        visitor_id=visitor_id,
        user_id=order.user_id,
        order_id=order.id,
        kind=order.kind,
        total_cents=order.total_cents,
        paid_at=order.paid_at,
    )
