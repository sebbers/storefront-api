"""Subscription state machine: every arrow, and every non-arrow raises."""

import pytest

from app.domain.subscription_state import (
    EVENTS,
    LIVE_STATUSES,
    STATUSES,
    TRANSITIONS,
    IllegalSubscriptionTransition,
    SubscriptionEvent,
    SubscriptionStatus,
    initial_status,
    is_live,
    next_status,
)

ARROWS: list[tuple[SubscriptionStatus, SubscriptionEvent, SubscriptionStatus]] = [
    # incomplete ─► trialing / active, or abandoned
    ("incomplete", "trial_started", "trialing"),
    ("incomplete", "payment_succeeded", "active"),
    ("incomplete", "cancel_now", "canceled"),
    # trialing ─► active when the first charge succeeds; past_due when it fails
    ("trialing", "payment_succeeded", "active"),
    ("trialing", "payment_failed", "past_due"),
    ("trialing", "period_ended_canceled", "canceled"),
    ("trialing", "cancel_now", "canceled"),
    # active ◄─► past_due, renewals keep it active
    ("active", "payment_succeeded", "active"),
    ("active", "payment_failed", "past_due"),
    ("active", "period_ended_canceled", "canceled"),
    ("active", "cancel_now", "canceled"),
    ("past_due", "payment_succeeded", "active"),
    ("past_due", "payment_failed", "past_due"),
    ("past_due", "retries_exhausted", "canceled"),
    ("past_due", "period_ended_canceled", "canceled"),
    ("past_due", "cancel_now", "canceled"),
]


@pytest.mark.parametrize(("current", "event", "expected"), ARROWS)
def test_every_arrow(current: SubscriptionStatus, event: SubscriptionEvent, expected: SubscriptionStatus) -> None:
    assert next_status(current, event) == expected


def test_arrow_table_matches_the_test_list() -> None:
    assert {(c, e): n for c, e, n in ARROWS} == dict(TRANSITIONS)


NON_ARROWS = [(s, e) for s in STATUSES for e in EVENTS if (s, e) not in TRANSITIONS]


@pytest.mark.parametrize(("current", "event"), NON_ARROWS)
def test_every_non_arrow_raises(current: SubscriptionStatus, event: SubscriptionEvent) -> None:
    with pytest.raises(IllegalSubscriptionTransition) as exc:
        next_status(current, event)
    assert exc.value.current == current and exc.value.event == event


def test_canceled_is_terminal() -> None:
    for event in EVENTS:
        with pytest.raises(IllegalSubscriptionTransition):
            next_status("canceled", event)


def test_nothing_goes_back_to_incomplete_or_trialing_except_from_incomplete() -> None:
    for (current, _event), new in TRANSITIONS.items():
        if new in ("incomplete", "trialing"):
            assert current == "incomplete"


def test_initial_status() -> None:
    assert initial_status(trial_days=14) == "trialing"
    assert initial_status(trial_days=0) == "active"


def test_live_statuses_match_the_unique_index() -> None:
    assert frozenset({"trialing", "active", "past_due"}) == LIVE_STATUSES
    assert is_live("past_due") and not is_live("canceled") and not is_live("incomplete")
