"""In-process domain events, run synchronously inside the caller's transaction.

A track plugs behavior into a flow without editing it: checkout emits "order.paid", and the
subscriptions, ledger and analytics modules each subscribe in their own file under
app/handlers/. If a subscriber raises, the whole transaction rolls back, so subscribers must
only do database work. Anything slow or external is enqueued as a job instead.

Events and their payloads:
  order.paid         order_id, user_id
  payment.succeeded  payment_id, order_id
  refund.succeeded   refund_id, payment_id, order_id
  order.refunded     order_id, fully (bool)
  user.registered    user_id
  user.logged_in     user_id, cart_token (guest cart cookie or None), visitor_id (or None)
  subscription.changed  subscription_id, from_status, to_status
"""

from collections import defaultdict
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

Subscriber = Callable[..., None]
_subscribers: dict[str, list[Subscriber]] = defaultdict(list)


def on(event: str) -> Callable[[Subscriber], Subscriber]:
    def register(fn: Subscriber) -> Subscriber:
        if fn not in _subscribers[event]:
            _subscribers[event].append(fn)
        return fn

    return register


def emit(session: Session, event: str, **data: Any) -> None:
    for fn in list(_subscribers[event]):
        fn(session, **data)


def subscribers(event: str) -> list[Subscriber]:
    return list(_subscribers[event])
