"""Analytics subscribers: link a visitor to the user on login, record paid orders.

Both run inside the emitter's transaction and only do database work (see app.events)."""

from typing import Any

from sqlalchemy.orm import Session

from app.clock import get_clock
from app.events import on
from app.services import analytics


@on("user.logged_in")
def link_visitor_on_login(session: Session, *, user_id: int, visitor_id: str | None = None, **_: Any) -> None:
    analytics.link_visitor(session, visitor_id=visitor_id, user_id=user_id)


@on("order.paid")
def record_order_paid(session: Session, *, order_id: int, **_: Any) -> None:
    analytics.record_order_paid(session, order_id=order_id, now=get_clock().now())
