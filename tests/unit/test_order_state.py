"""Every arrow of the order diagram, the stale events we ignore, and a sample of non-arrows."""

import itertools

import pytest

from app.domain.order_state import (
    IGNORED,
    ORDER_EVENTS,
    ORDER_STATUSES,
    TRANSITIONS,
    IllegalOrderTransition,
    is_paid,
    next_status,
)

ARROWS = [
    ("pending", "payment_succeeded", "paid"),
    ("pending", "payment_failed", "failed"),
    ("pending", "cancel", "canceled"),
    ("failed", "retry", "pending"),
    ("paid", "partial_refund", "partially_refunded"),
    ("paid", "full_refund", "refunded"),
    ("partially_refunded", "partial_refund", "partially_refunded"),
    ("partially_refunded", "full_refund", "refunded"),
]


@pytest.mark.parametrize(("current", "event", "expected"), ARROWS)
def test_every_arrow(current: str, event: str, expected: str) -> None:
    assert next_status(current, event) == expected  # type: ignore[arg-type]


def test_arrow_table_is_exactly_the_diagram() -> None:
    assert {(c, e): n for c, e, n in ARROWS} == TRANSITIONS


@pytest.mark.parametrize(
    ("current", "event"),
    [
        ("paid", "payment_succeeded"),  # webhook redelivered (C1)
        ("paid", "payment_failed"),  # failure from an earlier attempt delivered late (C8)
        ("refunded", "payment_succeeded"),
        ("partially_refunded", "payment_failed"),
        ("failed", "payment_failed"),
        ("pending", "retry"),
        ("refunded", "full_refund"),
        ("refunded", "partial_refund"),
        ("canceled", "cancel"),
    ],
)
def test_stale_and_duplicate_events_are_ignored(current: str, event: str) -> None:
    assert next_status(current, event) == current  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("current", "event"),
    [
        ("pending", "partial_refund"),  # can't refund what wasn't paid
        ("pending", "full_refund"),
        ("failed", "payment_succeeded"),  # must go through retry -> pending first
        ("failed", "full_refund"),
        ("canceled", "payment_succeeded"),  # money on a canceled order needs a person
        ("canceled", "retry"),
        ("paid", "cancel"),  # paid orders are refunded, not canceled
        ("refunded", "cancel"),
        ("partially_refunded", "cancel"),
    ],
)
def test_non_arrows_raise(current: str, event: str) -> None:
    with pytest.raises(IllegalOrderTransition):
        next_status(current, event)  # type: ignore[arg-type]


def test_every_pair_is_an_arrow_ignored_or_illegal() -> None:
    for current, event in itertools.product(ORDER_STATUSES, ORDER_EVENTS):
        assert not ((current, event) in TRANSITIONS and (current, event) in IGNORED)
        try:
            result = next_status(current, event)
        except IllegalOrderTransition:
            continue
        assert result in ORDER_STATUSES


def test_no_ignored_event_moves_a_paid_order_backwards() -> None:
    for status in ("paid", "partially_refunded", "refunded"):
        for event in ("payment_succeeded", "payment_failed", "retry"):
            assert next_status(status, event) == status  # type: ignore[arg-type]


def test_failed_order_retry_then_paid() -> None:
    assert next_status(next_status("failed", "retry"), "payment_succeeded") == "paid"


def test_is_paid() -> None:
    assert is_paid("paid") and is_paid("partially_refunded")
    assert not any(is_paid(s) for s in ("pending", "failed", "canceled", "refunded"))  # type: ignore[arg-type]
