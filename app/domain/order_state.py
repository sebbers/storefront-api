"""The order state machine (SPEC "State machines").

    pending ─► paid ─► partially_refunded ─► refunded
       │        └────────────────────────────►┘
       ├─► failed ─► (pending again on retry of the same order)
       └─► canceled

`next_status(current, event)` returns the new status. Three outcomes:

- an arrow in the diagram: the new status;
- a stale or duplicate event (a webhook redelivered, or delivered after a later one): the
  current status, unchanged. This is what makes redelivery (C1) and out-of-order delivery (C8)
  safe: an old event can never move an order backwards;
- anything else: IllegalOrderTransition, because it means our data and the provider disagree
  and a person has to look.
"""

from typing import Final, Literal

OrderStatus = Literal["pending", "paid", "failed", "canceled", "partially_refunded", "refunded"]
OrderEvent = Literal[
    "payment_succeeded",  # the payment for the order went through
    "payment_failed",  # the attempt failed; the customer may try again
    "retry",  # a new attempt started on a failed order (a new card on the same intent)
    "cancel",  # abandoned before payment
    "partial_refund",  # a refund that leaves part of the payment
    "full_refund",  # a refund that brings the refunded total to the payment amount
]

ORDER_STATUSES: Final[tuple[OrderStatus, ...]] = (
    "pending",
    "paid",
    "failed",
    "canceled",
    "partially_refunded",
    "refunded",
)
ORDER_EVENTS: Final[tuple[OrderEvent, ...]] = (
    "payment_succeeded",
    "payment_failed",
    "retry",
    "cancel",
    "partial_refund",
    "full_refund",
)

# The arrows of the diagram. A second partial refund keeps the order partially refunded.
TRANSITIONS: Final[dict[tuple[OrderStatus, OrderEvent], OrderStatus]] = {
    ("pending", "payment_succeeded"): "paid",
    ("pending", "payment_failed"): "failed",
    ("pending", "cancel"): "canceled",
    ("failed", "retry"): "pending",
    ("paid", "partial_refund"): "partially_refunded",
    ("paid", "full_refund"): "refunded",
    ("partially_refunded", "partial_refund"): "partially_refunded",
    ("partially_refunded", "full_refund"): "refunded",
}

# Events that arrive after the order has already moved past them. They are ignored.
_PAID_OR_LATER: Final[tuple[OrderStatus, ...]] = ("paid", "partially_refunded", "refunded")
IGNORED: Final[frozenset[tuple[OrderStatus, OrderEvent]]] = frozenset(
    {
        # Redelivered or late payment events once the money is in.
        *((s, "payment_succeeded") for s in _PAID_OR_LATER),
        *((s, "payment_failed") for s in _PAID_OR_LATER),
        *((s, "retry") for s in _PAID_OR_LATER),
        # A failure redelivered, a retry signal for an order that is already retrying.
        ("failed", "payment_failed"),
        ("pending", "retry"),
        # A late failure or retry signal for an order that was canceled.
        ("canceled", "payment_failed"),
        ("canceled", "cancel"),
        # A refund event redelivered after the order was fully refunded.
        ("refunded", "partial_refund"),
        ("refunded", "full_refund"),
    }
)


class IllegalOrderTransition(ValueError):
    def __init__(self, current: OrderStatus, event: OrderEvent):
        super().__init__(f"order cannot go from {current!r} on {event!r}")
        self.current = current
        self.event = event


def next_status(current: OrderStatus, event: OrderEvent) -> OrderStatus:
    new = TRANSITIONS.get((current, event))
    if new is not None:
        return new
    if (current, event) in IGNORED:
        return current
    raise IllegalOrderTransition(current, event)


def is_paid(status: OrderStatus) -> bool:
    """Money was collected: the customer gets their keys and downloads."""
    return status in ("paid", "partially_refunded")
