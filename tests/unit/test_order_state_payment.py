"""The payment state machine: arrows, skips along arrows, ignored stale events, non-arrows."""

import itertools

import pytest

from app.domain.payment_state import (
    PAYMENT_STATUSES,
    IllegalPaymentTransition,
    PaymentStatus,
    accepts_event,
    from_intent_status,
    next_status,
)


@pytest.mark.parametrize(
    ("current", "event"),
    [
        # The diagram's arrows.
        ("processing", "succeeded"),
        ("processing", "failed"),
        ("processing", "canceled"),
        ("requires_action", "processing"),
        # Skips along the arrows (no processing webhook for most card payments).
        ("requires_action", "succeeded"),
        ("requires_action", "failed"),
        ("requires_action", "canceled"),
        # A failed attempt retried on the same intent.
        ("failed", "requires_action"),
        ("failed", "processing"),
        ("failed", "succeeded"),
        ("failed", "canceled"),
    ],
)
def test_forward_moves(current: str, event: str) -> None:
    assert next_status(current, event) == event  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("current", "event"),
    [
        ("succeeded", "processing"),  # C8: processing delivered after succeeded
        ("succeeded", "requires_action"),
        ("succeeded", "succeeded"),  # C1: redelivery
        ("succeeded", "failed"),  # an earlier attempt's failure delivered late
        ("succeeded", "canceled"),
        ("processing", "requires_action"),
        ("processing", "processing"),
        ("requires_action", "requires_action"),
        ("failed", "failed"),
        ("canceled", "processing"),
        ("canceled", "canceled"),
        ("canceled", "failed"),
    ],
)
def test_stale_events_are_ignored(current: str, event: str) -> None:
    assert next_status(current, event) == current  # type: ignore[arg-type]


def test_succeeded_on_a_canceled_payment_raises() -> None:
    with pytest.raises(IllegalPaymentTransition):
        next_status("canceled", "succeeded")


def test_succeeded_is_final() -> None:
    for event in PAYMENT_STATUSES:
        assert next_status("succeeded", event) == "succeeded"


def test_every_pair_is_defined() -> None:
    illegal = []
    for current, event in itertools.product(PAYMENT_STATUSES, PAYMENT_STATUSES):
        try:
            next_status(current, event)
        except IllegalPaymentTransition:
            illegal.append((current, event))
    assert illegal == [("canceled", "succeeded")]


def test_out_of_order_sequence_ends_succeeded() -> None:
    status = next_status("requires_action", "succeeded")
    status = next_status(status, "processing")
    assert status == "succeeded"


@pytest.mark.parametrize(
    ("intent", "stored"),
    [
        ("requires_payment_method", "requires_action"),
        ("requires_confirmation", "requires_action"),
        ("requires_action", "requires_action"),
        ("processing", "processing"),
        ("succeeded", "processing"),
        ("canceled", "canceled"),
    ],
)
def test_from_intent_status(intent: str, stored: str) -> None:
    assert from_intent_status(intent) == stored


# --- event-time ordering (C8 for sequences without a succeeded) ---------------------------


@pytest.mark.parametrize(
    ("current", "reported", "created", "last", "expected"),
    [
        # A stale processing after a newer failure: the failure stands.
        ("failed", "processing", 100, 200, False),
        ("failed", "requires_action", 100, 200, False),
        # Same second as the failure: not proof it came after, so the failure stands.
        ("failed", "processing", 200, 200, False),
        # No event time: a failed payment is never reopened on an event we can't place.
        ("failed", "processing", None, 200, False),
        ("failed", "processing", None, None, False),
        # A genuinely newer attempt (a new card) reopens it.
        ("failed", "processing", 300, 200, True),
        ("failed", "requires_action", 300, None, True),
        # Any older non-succeeded event is ignored, whatever the status.
        ("processing", "failed", 100, 200, False),
        ("requires_action", "canceled", 100, 200, False),
        # Newer, equal or unplaceable events go to the state machine as before.
        ("processing", "failed", 200, 200, True),
        ("processing", "failed", None, 200, True),
        ("requires_action", "processing", 300, 200, True),
        # succeeded always goes through: money moved.
        ("failed", "succeeded", 100, 200, True),
        ("processing", "succeeded", None, None, True),
    ],
)
def test_accepts_event_orders_by_event_time(
    current: PaymentStatus, reported: PaymentStatus, created: int | None, last: int | None, expected: bool
) -> None:
    assert accepts_event(current, reported, event_created=created, last_applied_created=last) is expected
