"""The subscription state machine (SPEC "State machines").

    incomplete ─► trialing ─► active ◄─► past_due ─► canceled
        │                       │                       ▲
        └─► canceled            └─(period end, cancel_at_period_end)─┘

The diagram's arrows, plus the ones the renewal engine needs to be total:

- a trial that ends with a failed first charge goes trialing ─► past_due (same dunning as any
  failed renewal), and a renewal that succeeds keeps an active subscription active;
- `cancel_at_period_end` is honoured at the end of any live period (trialing, active, or a
  past_due one the customer gave up on);
- an admin can cancel any live (or incomplete) subscription immediately.

`canceled` is terminal: resubscribing creates a new subscription. Every illegal transition
raises, because it means two parts of the system disagree about a subscription.
"""

from typing import Final, Literal

SubscriptionStatus = Literal["incomplete", "trialing", "active", "past_due", "canceled"]
SubscriptionEvent = Literal[
    "trial_started",  # an incomplete subscription began its free trial
    "payment_succeeded",  # the charge for a period went through (first, renewal or retry)
    "payment_failed",  # the charge for a period failed, needs authentication, or had no card
    "retries_exhausted",  # the last dunning retry failed
    "period_ended_canceled",  # the period ended with cancel_at_period_end set
    "cancel_now",  # canceled immediately (admin), or an incomplete one abandoned
]

STATUSES: Final[tuple[SubscriptionStatus, ...]] = ("incomplete", "trialing", "active", "past_due", "canceled")
EVENTS: Final[tuple[SubscriptionEvent, ...]] = (
    "trial_started",
    "payment_succeeded",
    "payment_failed",
    "retries_exhausted",
    "period_ended_canceled",
    "cancel_now",
)
# The statuses the partial unique index `subscriptions_one_live` covers.
LIVE_STATUSES: Final[frozenset[SubscriptionStatus]] = frozenset({"trialing", "active", "past_due"})

TRANSITIONS: Final[dict[tuple[SubscriptionStatus, SubscriptionEvent], SubscriptionStatus]] = {
    ("incomplete", "trial_started"): "trialing",
    ("incomplete", "payment_succeeded"): "active",
    ("incomplete", "cancel_now"): "canceled",
    ("trialing", "payment_succeeded"): "active",
    ("trialing", "payment_failed"): "past_due",
    ("trialing", "period_ended_canceled"): "canceled",
    ("trialing", "cancel_now"): "canceled",
    ("active", "payment_succeeded"): "active",
    ("active", "payment_failed"): "past_due",
    ("active", "period_ended_canceled"): "canceled",
    ("active", "cancel_now"): "canceled",
    ("past_due", "payment_succeeded"): "active",
    ("past_due", "payment_failed"): "past_due",
    ("past_due", "retries_exhausted"): "canceled",
    ("past_due", "period_ended_canceled"): "canceled",
    ("past_due", "cancel_now"): "canceled",
}


class IllegalSubscriptionTransition(ValueError):
    def __init__(self, current: str, event: str):
        super().__init__(f"subscription cannot go from {current!r} on {event!r}")
        self.current = current
        self.event = event


def next_status(current: SubscriptionStatus, event: SubscriptionEvent) -> SubscriptionStatus:
    new = TRANSITIONS.get((current, event))
    if new is None:
        raise IllegalSubscriptionTransition(current, event)
    return new


def initial_status(*, trial_days: int) -> SubscriptionStatus:
    """A subscription created from a paid order starts trialing if its price has a trial."""
    return "trialing" if trial_days > 0 else "active"


def is_live(status: str) -> bool:
    return status in LIVE_STATUSES
