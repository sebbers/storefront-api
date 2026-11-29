"""Billing period math: calendar months with month-end clamping that keeps the anchor day,
yearly periods on Feb 29, trials, the dunning retry schedule and per-period discounts."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.domain.billing_periods import (
    RETRY_OFFSETS_DAYS,
    BillingPeriodError,
    add_interval,
    days_in_month,
    next_retry_at,
    period_discount_cents,
    trial_end,
)


def at(y: int, m: int, d: int, h: int = 12, minute: int = 0) -> datetime:
    return datetime(y, m, d, h, minute, tzinfo=UTC)


# --- days_in_month ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("year", "month", "days"),
    [(2025, 1, 31), (2025, 2, 28), (2024, 2, 29), (2000, 2, 29), (1900, 2, 28), (2025, 4, 30), (2025, 12, 31)],
)
def test_days_in_month(year: int, month: int, days: int) -> None:
    assert days_in_month(year, month) == days


# --- monthly ----------------------------------------------------------------------------


def test_month_simple() -> None:
    assert add_interval(at(2025, 3, 15), "month", 1, 15) == at(2025, 4, 15)


def test_month_keeps_time_of_day_and_timezone() -> None:
    start = datetime(2025, 3, 15, 23, 59, 58, 123456, tzinfo=UTC)
    end = add_interval(start, "month", 1, 15)
    assert end == datetime(2025, 4, 15, 23, 59, 58, 123456, tzinfo=UTC)
    assert end.tzinfo is UTC


def test_jan_31_clamps_to_feb_28_in_a_common_year() -> None:
    assert add_interval(at(2025, 1, 31), "month", 1, 31) == at(2025, 2, 28)


def test_jan_31_clamps_to_feb_29_in_a_leap_year() -> None:
    assert add_interval(at(2024, 1, 31), "month", 1, 31) == at(2024, 2, 29)


def test_anchor_is_preserved_after_clamping() -> None:
    """Jan 31 -> Feb 28 -> Mar 31, not Mar 28: the next period starts from the clamped date
    but lands on the anchor day again."""
    feb = add_interval(at(2025, 1, 31), "month", 1, 31)
    mar = add_interval(feb, "month", 1, 31)
    apr = add_interval(mar, "month", 1, 31)
    may = add_interval(apr, "month", 1, 31)
    assert (feb, mar, apr, may) == (at(2025, 2, 28), at(2025, 3, 31), at(2025, 4, 30), at(2025, 5, 31))


def test_anchor_30_through_february() -> None:
    feb = add_interval(at(2024, 1, 30), "month", 1, 30)
    assert feb == at(2024, 2, 29)
    assert add_interval(feb, "month", 1, 30) == at(2024, 3, 30)


def test_a_year_of_monthly_periods_from_jan_31() -> None:
    d = at(2025, 1, 31)
    ends = []
    for _ in range(12):
        d = add_interval(d, "month", 1, 31)
        ends.append((d.month, d.day))
    assert ends == [
        (2, 28), (3, 31), (4, 30), (5, 31), (6, 30), (7, 31),
        (8, 31), (9, 30), (10, 31), (11, 30), (12, 31), (1, 31),
    ]  # fmt: skip
    assert d.year == 2026


def test_month_rolls_over_the_year() -> None:
    assert add_interval(at(2025, 12, 15), "month", 1, 15) == at(2026, 1, 15)
    assert add_interval(at(2025, 11, 30), "month", 3, 30) == at(2026, 2, 28)


def test_interval_count_skips_months() -> None:
    assert add_interval(at(2025, 1, 31), "month", 3, 31) == at(2025, 4, 30)
    assert add_interval(at(2025, 1, 15), "month", 24, 15) == at(2027, 1, 15)


def test_anchor_later_than_start_day_moves_forward_to_anchor() -> None:
    """After a clamp the start day is below the anchor; the anchor wins in the target month."""
    assert add_interval(at(2025, 2, 28), "month", 1, 31) == at(2025, 3, 31)
    assert add_interval(at(2025, 2, 28), "month", 1, 28) == at(2025, 3, 28)


# --- yearly -----------------------------------------------------------------------------


def test_year_simple() -> None:
    assert add_interval(at(2025, 6, 1), "year", 1, 1) == at(2026, 6, 1)


def test_yearly_on_feb_29_clamps_then_returns_in_leap_years() -> None:
    y2025 = add_interval(at(2024, 2, 29), "year", 1, 29)
    y2026 = add_interval(y2025, "year", 1, 29)
    y2027 = add_interval(y2026, "year", 1, 29)
    y2028 = add_interval(y2027, "year", 1, 29)
    assert (y2025, y2026, y2027, y2028) == (at(2025, 2, 28), at(2026, 2, 28), at(2027, 2, 28), at(2028, 2, 29))


def test_yearly_multi_year_from_feb_29() -> None:
    assert add_interval(at(2024, 2, 29), "year", 4, 29) == at(2028, 2, 29)
    assert add_interval(at(2024, 2, 29), "year", 2, 29) == at(2026, 2, 28)


# --- validation -------------------------------------------------------------------------


def test_rejects_naive_datetimes() -> None:
    with pytest.raises(BillingPeriodError):
        add_interval(datetime(2025, 1, 1), "month", 1, 1)


@pytest.mark.parametrize("count", [0, -1])
def test_rejects_non_positive_count(count: int) -> None:
    with pytest.raises(BillingPeriodError):
        add_interval(at(2025, 1, 1), "month", count, 1)


@pytest.mark.parametrize("anchor", [0, 32])
def test_rejects_bad_anchor(anchor: int) -> None:
    with pytest.raises(BillingPeriodError):
        add_interval(at(2025, 1, 1), "month", 1, anchor)


def test_rejects_unknown_interval() -> None:
    with pytest.raises(BillingPeriodError):
        add_interval(at(2025, 1, 1), "week", 1, 1)  # type: ignore[arg-type]


def test_result_is_always_after_start() -> None:
    start = at(2025, 1, 1)
    for anchor in range(1, 32):
        for interval in ("month", "year"):
            assert add_interval(start, interval, 1, anchor) > start  # type: ignore[arg-type]


def test_non_utc_offsets_are_kept() -> None:
    tz = timezone(timedelta(hours=-5))
    start = datetime(2025, 1, 31, 8, 0, tzinfo=tz)
    assert add_interval(start, "month", 1, 31) == datetime(2025, 2, 28, 8, 0, tzinfo=tz)


# --- trials -----------------------------------------------------------------------------


def test_trial_end_is_start_plus_days() -> None:
    assert trial_end(at(2025, 1, 30, 9, 30), 14) == at(2025, 2, 13, 9, 30)
    assert trial_end(at(2024, 2, 20), 10) == at(2024, 3, 1)


def test_trial_end_rejects_zero_days() -> None:
    with pytest.raises(BillingPeriodError):
        trial_end(at(2025, 1, 1), 0)


# --- dunning schedule -------------------------------------------------------------------


def test_retry_schedule_is_1_3_5_days_after_the_first_failure() -> None:
    first = at(2025, 3, 1)
    assert RETRY_OFFSETS_DAYS == (1, 3, 5)
    assert next_retry_at(first, 0) == at(2025, 3, 2)
    assert next_retry_at(first, 1) == at(2025, 3, 4)
    assert next_retry_at(first, 2) == at(2025, 3, 6)
    assert next_retry_at(first, 3) is None  # every retry used: cancel


def test_retry_schedule_rejects_negative_count() -> None:
    with pytest.raises(BillingPeriodError):
        next_retry_at(at(2025, 3, 1), -1)


# --- per-period discounts ---------------------------------------------------------------


def test_percent_discount_rounds_half_up() -> None:
    assert period_discount_cents(999, kind="percent", percent_off=15, amount_off_cents=None) == 150
    assert period_discount_cents(1000, kind="percent", percent_off=100, amount_off_cents=None) == 1000


def test_amount_discount_never_exceeds_the_subtotal() -> None:
    assert period_discount_cents(1000, kind="amount", percent_off=None, amount_off_cents=300) == 300
    assert period_discount_cents(200, kind="amount", percent_off=None, amount_off_cents=300) == 200


def test_discount_on_zero_subtotal_is_zero() -> None:
    assert period_discount_cents(0, kind="percent", percent_off=50, amount_off_cents=None) == 0


def test_malformed_discount_is_rejected() -> None:
    with pytest.raises(BillingPeriodError):
        period_discount_cents(1000, kind="percent", percent_off=None, amount_off_cents=None)
    with pytest.raises(BillingPeriodError):
        period_discount_cents(1000, kind="amount", percent_off=None, amount_off_cents=None)
    with pytest.raises(BillingPeriodError):
        period_discount_cents(1000, kind="bogus", percent_off=10, amount_off_cents=None)
