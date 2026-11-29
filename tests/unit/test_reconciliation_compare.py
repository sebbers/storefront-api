"""Reconciliation's pure comparison of a day's payments/refunds with the ledger."""

from datetime import UTC, date, datetime, timedelta

from app.repositories.ledger import CashSource, Posting
from app.services.reconciliation import Comparison, compare, day_window, scheduled_day

START, END = day_window(date(2026, 3, 10))
NOON = START + timedelta(hours=12)


def src(kind: str, sid: int, cents: int, provider: str = "stripe", at: datetime = NOON) -> CashSource:
    return CashSource(kind, sid, provider, cents, at)


def post(
    tx: int,
    kind: str,
    sid: int,
    cash: dict[str, int],
    *,
    at: datetime = NOON,
    status: str | None = "succeeded",
    source_at: datetime | None = NOON,
) -> Posting:
    return Posting(tx, kind, sid, at, cash, status, source_at)


def kinds(result: Comparison) -> list[str]:
    return sorted(m.kind for m in result.mismatches)


def test_day_window_is_one_utc_day() -> None:
    start, end = day_window(date(2026, 3, 10))
    assert (start, end) == (datetime(2026, 3, 10, tzinfo=UTC), datetime(2026, 3, 11, tzinfo=UTC))


def test_matching_day_is_balanced() -> None:
    result = compare(
        sources=[src("payment", 1, 1000), src("payment", 2, 500, "paypal"), src("refund", 3, -200)],
        postings=[
            post(10, "payment", 1, {"stripe": 1000}),
            post(11, "payment", 2, {"paypal": 500}),
            post(12, "refund", 3, {"stripe": -200}),
        ],
        start=START,
        end=END,
    )
    assert result.status == "balanced"
    assert result.mismatches == []
    by_provider = {p.provider: p for p in result.providers}
    assert by_provider["stripe"].payments_cents == 1000
    assert by_provider["stripe"].refunds_cents == 200
    assert by_provider["stripe"].expected_cents == by_provider["stripe"].ledger_cents == 800
    assert by_provider["paypal"].difference_cents == 0


def test_empty_day_is_balanced() -> None:
    result = compare(sources=[], postings=[], start=START, end=END)
    assert result.status == "balanced" and result.providers == []


def test_missing_posting_is_caught() -> None:
    result = compare(sources=[src("payment", 1, 1000)], postings=[], start=START, end=END)
    assert result.status == "mismatched"
    assert kinds(result) == ["cash_mismatch", "missing_posting"]
    missing = next(m for m in result.mismatches if m.kind == "missing_posting")
    assert (missing.source_type, missing.source_id, missing.expected_cents) == ("payment", 1, 1000)


def test_amount_mismatch_is_caught() -> None:
    result = compare(
        sources=[src("payment", 1, 1000)], postings=[post(10, "payment", 1, {"stripe": 900})], start=START, end=END
    )
    assert kinds(result) == ["amount_mismatch", "cash_mismatch"]
    m = next(m for m in result.mismatches if m.kind == "amount_mismatch")
    assert (m.expected_cents, m.actual_cents, m.transaction_id) == (1000, 900, 10)


def test_posting_to_the_wrong_provider_is_an_amount_mismatch() -> None:
    result = compare(
        sources=[src("payment", 1, 1000)], postings=[post(10, "payment", 1, {"paypal": 1000})], start=START, end=END
    )
    assert kinds(result) == ["amount_mismatch", "cash_mismatch", "cash_mismatch"]


def test_posting_without_a_succeeded_source_is_an_orphan() -> None:
    result = compare(
        sources=[],
        postings=[
            post(10, "payment", 1, {"stripe": 1000}, status="failed"),
            post(11, "refund", 2, {"stripe": -100}, status=None, source_at=None),
        ],
        start=START,
        end=END,
    )
    assert kinds(result) == ["cash_mismatch", "orphan_posting", "orphan_posting"]


def test_posting_on_another_day_is_a_timing_mismatch() -> None:
    yesterday = NOON - timedelta(days=1)
    result = compare(
        sources=[src("payment", 1, 1000)],
        postings=[post(10, "payment", 1, {"stripe": 1000}, at=yesterday)],
        start=START,
        end=END,
    )
    assert kinds(result) == ["cash_mismatch", "timing_mismatch"]
    # And seen from the day it was posted on: a posting whose source succeeded another day.
    other = compare(
        sources=[],
        postings=[post(10, "payment", 1, {"stripe": 1000}, at=NOON, source_at=NOON + timedelta(days=1))],
        start=START,
        end=END,
    )
    assert kinds(other) == ["cash_mismatch", "timing_mismatch"]


def test_non_cash_sources_are_not_matched_but_their_cash_counts() -> None:
    result = compare(
        sources=[], postings=[post(10, "invoice", 1, {}, status=None, source_at=None)], start=START, end=END
    )
    assert result.status == "balanced"


def test_scheduled_day_is_the_last_complete_day_of_the_bucket() -> None:
    bucket = int(datetime(2026, 3, 11, 0, 5, tzinfo=UTC).timestamp()) // 86_400
    assert scheduled_day(bucket, now=datetime(2026, 3, 12, tzinfo=UTC)) == date(2026, 3, 10)
    assert scheduled_day(None, now=datetime(2026, 3, 11, 0, 5, tzinfo=UTC)) == date(2026, 3, 10)
    assert scheduled_day(True, now=datetime(2026, 3, 11, 0, 5, tzinfo=UTC)) == date(2026, 3, 10)
