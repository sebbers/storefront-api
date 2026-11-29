"""Billing period math for subscriptions. Pure functions: no database, no clock.

Calendar months, not 30-day blocks. A period that starts on the 31st ends on the last day of a
shorter month (Jan 31 + 1 month = Feb 28, or Feb 29 in a leap year), and the subscription's
`anchor_day` remembers the 31st so the period after that lands on Mar 31 again rather than
drifting to Mar 28. Yearly periods anchored on Feb 29 renew on Feb 28 in common years and on
Feb 29 in leap years.

The time of day and the UTC offset of the start are kept. Timestamps in this system are
`timestamptz` read back in UTC, so "the 31st" means the 31st in UTC.
"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta
from typing import Final, Literal

from app.domain.money import Money

Interval = Literal["month", "year"]

# Dunning: failed renewals are retried 1, 3 and 5 days after the first failure. After the last
# retry fails the subscription is canceled.
RETRY_OFFSETS_DAYS: Final[tuple[int, ...]] = (1, 3, 5)


class BillingPeriodError(ValueError):
    pass


def days_in_month(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def add_interval(start: datetime, interval: Interval, count: int, anchor_day: int) -> datetime:
    """`start` plus `count` months or years, landing on `anchor_day` (clamped to the length of
    the target month)."""
    if start.tzinfo is None:
        raise BillingPeriodError("billing dates must be timezone-aware")
    if count <= 0:
        raise BillingPeriodError(f"interval count must be positive, got {count}")
    if not 1 <= anchor_day <= 31:
        raise BillingPeriodError(f"anchor day must be 1..31, got {anchor_day}")
    if interval == "month":
        months = start.month - 1 + count
        year, month = start.year + months // 12, months % 12 + 1
    elif interval == "year":
        year, month = start.year + count, start.month
    else:
        raise BillingPeriodError(f"unknown interval {interval!r}")
    return start.replace(year=year, month=month, day=min(anchor_day, days_in_month(year, month)))


def trial_end(start: datetime, trial_days: int) -> datetime:
    """A trial is a whole number of days, not calendar months."""
    if trial_days <= 0:
        raise BillingPeriodError(f"trial days must be positive, got {trial_days}")
    return start + timedelta(days=trial_days)


def next_retry_at(first_failure_at: datetime, retries_done: int) -> datetime | None:
    """When to retry a failed renewal, given how many retries have already failed. None means
    the schedule is used up and the subscription should be canceled."""
    if retries_done < 0:
        raise BillingPeriodError(f"retries done can't be negative, got {retries_done}")
    if retries_done >= len(RETRY_OFFSETS_DAYS):
        return None
    return first_failure_at + timedelta(days=RETRY_OFFSETS_DAYS[retries_done])


def period_discount_cents(
    subtotal_cents: int, *, kind: str, percent_off: int | None, amount_off_cents: int | None
) -> int:
    """The discount on one billing period's subtotal: a percentage rounded half-up to the cent
    (docs/decisions/0001-rounding.md), or a fixed amount capped at the subtotal."""
    if kind == "percent":
        if percent_off is None:
            raise BillingPeriodError("a percent discount needs percent_off")
        return min(Money(subtotal_cents).percent(percent_off).cents, subtotal_cents)
    if kind == "amount":
        if amount_off_cents is None:
            raise BillingPeriodError("an amount discount needs amount_off_cents")
        return min(amount_off_cents, subtotal_cents)
    raise BillingPeriodError(f"unknown discount kind {kind!r}")
