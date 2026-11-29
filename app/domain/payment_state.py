"""The payment state machine (SPEC "State machines").

    requires_action ─► processing ─► succeeded | failed | canceled

A payment row mirrors one provider PaymentIntent, and the provider reports it through webhooks
that can arrive late, twice, or out of order (C8). So `next_status(current, event)` follows
three rules:

1. Skipping ahead is allowed. Card payments often go from requires_action straight to
   succeeded without a `processing` webhook, so any status reachable along the diagram's
   arrows is a legal next status.
2. Going backwards is ignored: `processing` arriving after `succeeded` returns `succeeded`.
   A duplicate event returns the current status.
3. `failed` is not final for the intent: the customer can try another card on the same
   PaymentIntent (the order's "failed -> pending on retry" arrow), so a failed payment can
   move to requires_action, processing or succeeded again. `succeeded` and `canceled` are final;
   a `succeeded` for a canceled payment means money moved on something we gave up on, which
   raises so a person looks at it.

Rule 3 alone would let a stale event undo a failure: ACH/SEPA intents report `processing` (t1)
then `payment_failed` (t2), and if they arrive failed-then-processing the payment would go
failed -> processing and sit there forever. So `accepts_event` also compares the provider's
event times (Stripe's `event.created`): an event older than the newest one already applied
for the same intent is ignored, and a failed payment only moves back to requires_action or
processing on an event strictly newer than everything applied so far. `succeeded` is always
accepted: it means money moved, whatever order the events came in.
"""

from typing import Final, Literal

PaymentStatus = Literal["requires_action", "processing", "succeeded", "failed", "canceled"]

PAYMENT_STATUSES: Final[tuple[PaymentStatus, ...]] = (
    "requires_action",
    "processing",
    "succeeded",
    "failed",
    "canceled",
)

# Legal moves, including skips along the diagram's arrows and the retry of a failed intent.
TRANSITIONS: Final[dict[PaymentStatus, frozenset[PaymentStatus]]] = {
    "requires_action": frozenset({"processing", "succeeded", "failed", "canceled"}),
    "processing": frozenset({"succeeded", "failed", "canceled"}),
    "failed": frozenset({"requires_action", "processing", "succeeded", "canceled"}),
    "succeeded": frozenset(),
    "canceled": frozenset(),
}

# Events that are stale given the current status: ignored, the status stays.
IGNORED: Final[dict[PaymentStatus, frozenset[PaymentStatus]]] = {
    "requires_action": frozenset({"requires_action"}),
    "processing": frozenset({"processing", "requires_action"}),
    "failed": frozenset({"failed"}),
    "succeeded": frozenset({"requires_action", "processing", "succeeded", "failed", "canceled"}),
    "canceled": frozenset({"requires_action", "processing", "failed", "canceled"}),
}


class IllegalPaymentTransition(ValueError):
    def __init__(self, current: PaymentStatus, event: PaymentStatus):
        super().__init__(f"payment cannot go from {current!r} to {event!r}")
        self.current = current
        self.event = event


def next_status(current: PaymentStatus, event: PaymentStatus) -> PaymentStatus:
    """`event` is the status the provider reports (payment_intent.succeeded -> "succeeded")."""
    if event in TRANSITIONS[current]:
        return event
    if event in IGNORED[current]:
        return current
    raise IllegalPaymentTransition(current, event)


def accepts_event(
    current: PaymentStatus,
    reported: PaymentStatus,
    *,
    event_created: int | None,
    last_applied_created: int | None,
) -> bool:
    """Whether an event may be applied at all, given its time and the newest applied event's
    time for the same intent (Unix seconds, None when unknown). False means ignore it."""
    if reported == "succeeded":
        return True
    if event_created is not None and last_applied_created is not None and event_created < last_applied_created:
        return False
    if current == "failed" and reported in ("requires_action", "processing"):
        # Reopening a failed attempt needs proof that this event came after the failure.
        return event_created is not None and (last_applied_created is None or event_created > last_applied_created)
    return True


def from_intent_status(intent_status: str) -> PaymentStatus:
    """The status to store for a freshly created PaymentIntent. Everything before the customer
    confirms is requires_action from our side; the webhooks take it from there."""
    if intent_status == "processing":
        return "processing"
    if intent_status == "canceled":
        return "canceled"
    if intent_status == "succeeded":
        # Never trust a creation response to mark money as collected: the succeeded webhook
        # does that, in the same transaction as fulfilment.
        return "processing"
    return "requires_action"
