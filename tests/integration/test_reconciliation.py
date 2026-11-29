"""Daily reconciliation against real payments, refunds and ledger rows."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.errors import AppError
from app.jobs.registry import get_handler
from app.services import ledger, reconciliation
from tests.factories import make_user
from tests.factories.commerce import emails
from tests.factories.ledger import DAY, audits, make_order, make_payment, make_refund, pay, refund

RUN_DATE = DAY.date()
NOW = DAY + timedelta(days=1)


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db)


@pytest.fixture
def admins(db: Session) -> list[str]:
    addresses = ["ledger-admin-1@example.com", "ledger-admin-2@example.com"]
    for address in addresses:
        make_user(db, role="admin", email=address)
    return addresses


def kinds(run: reconciliation.ReconciliationRunOut) -> list[str]:
    return sorted(m.kind for m in run.summary.mismatches)


def reconciliation_emails(db: Session) -> list[str]:
    return [e.payload["to"] for e in emails(db, "base") if "reconciliation" in e.payload["context"]["title"]]


def test_a_correct_day_is_balanced(db: Session, user: int, admins: list[str]) -> None:
    p1 = pay(db, make_order(db, user, net_cents=10_000, tax_cents=725), 10_725, provider="stripe")
    pay(db, make_order(db, user, net_cents=500), 500, provider="paypal")
    refund(db, p1, 1000, at=DAY + timedelta(hours=3))
    # Activity on neighbouring days is not this day's business.
    pay(db, make_order(db, user, net_cents=700), 700, at=DAY - timedelta(days=1))
    make_payment(db, make_order(db, user, net_cents=300), 300, at=DAY + timedelta(days=1))  # unposted, tomorrow

    run = reconciliation.reconcile(db, RUN_DATE, now=NOW)
    assert run.status == "balanced", run.summary.mismatches
    providers = {p.provider: p for p in run.summary.providers}
    assert (providers["stripe"].payments_cents, providers["stripe"].refunds_cents) == (10_725, 1000)
    assert providers["stripe"].ledger_cents == providers["stripe"].expected_cents == 9725
    assert providers["paypal"].ledger_cents == 500
    assert run.summary.counts.model_dump() == {"payments": 2, "refunds": 1, "postings": 3}
    assert reconciliation_emails(db) == []
    assert audits(db, "ledger.reconciliation_mismatched") == []


def test_reconciliation_catches_a_missing_posting(db: Session, user: int, admins: list[str]) -> None:
    pay(db, make_order(db, user, net_cents=1000), 1000)
    unposted = make_payment(db, make_order(db, user, net_cents=2500), 2500)  # no event: never posted

    run = reconciliation.reconcile(db, RUN_DATE, now=NOW)
    assert run.status == "mismatched"
    assert kinds(run) == ["cash_mismatch", "missing_posting"]
    missing = next(m for m in run.summary.mismatches if m.kind == "missing_posting")
    assert (missing.source_type, missing.source_id, missing.expected_cents) == ("payment", unposted, 2500)
    cash = next(m for m in run.summary.mismatches if m.kind == "cash_mismatch")
    assert (cash.provider, cash.expected_cents, cash.actual_cents) == ("fake", 3500, 1000)

    (audit_row,) = audits(db, "ledger.reconciliation_mismatched")
    assert audit_row.entity_id == run.id
    assert sorted(reconciliation_emails(db)) == sorted(admins)
    (mail, *_) = emails(db, "base")
    assert "missing_posting" in mail.payload["context"]["body"]
    assert str(RUN_DATE) in mail.payload["context"]["title"]


def test_reconciliation_catches_a_missing_refund_posting(db: Session, user: int, admins: list[str]) -> None:
    payment = pay(db, make_order(db, user, net_cents=1000), 1000)
    unposted = make_refund(db, payment, 300)
    run = reconciliation.reconcile(db, RUN_DATE, now=NOW)
    missing = next(m for m in run.summary.mismatches if m.kind == "missing_posting")
    assert (missing.source_type, missing.source_id, missing.expected_cents) == ("refund", unposted, -300)


def test_reconciliation_catches_an_amount_mismatch(db: Session, user: int, admins: list[str]) -> None:
    payment = pay(db, make_order(db, user, net_cents=1000), 1000)
    # The payment's amount is corrected after posting (say, from the provider's dashboard);
    # the ledger still says 1000.
    db.execute(
        text("UPDATE payments SET amount_cents = 1200, updated_at = :at WHERE id = :id"), {"at": DAY, "id": payment}
    )

    run = reconciliation.reconcile(db, RUN_DATE, now=NOW)
    assert kinds(run) == ["amount_mismatch", "cash_mismatch"]
    mismatch = next(m for m in run.summary.mismatches if m.kind == "amount_mismatch")
    assert (mismatch.source_id, mismatch.expected_cents, mismatch.actual_cents) == (payment, 1200, 1000)


def test_reconciliation_catches_a_posting_for_a_payment_that_did_not_succeed(
    db: Session, user: int, admins: list[str]
) -> None:
    payment = pay(db, make_order(db, user, net_cents=1000), 1000)
    db.execute(text("UPDATE payments SET status = 'failed' WHERE id = :id"), {"id": payment})
    run = reconciliation.reconcile(db, RUN_DATE, now=NOW)
    assert kinds(run) == ["cash_mismatch", "orphan_posting"]


def test_rerun_replaces_the_days_row_and_does_not_email_the_same_findings_twice(
    db: Session, user: int, admins: list[str]
) -> None:
    unposted = make_payment(db, make_order(db, user, net_cents=1000), 1000)
    first = reconciliation.reconcile(db, RUN_DATE, now=NOW)
    again = reconciliation.reconcile(db, RUN_DATE, now=NOW + timedelta(hours=1))
    assert again.id == first.id and again.status == "mismatched"
    assert len(reconciliation_emails(db)) == len(admins)  # same findings: no second email

    ledger.backfill(db, actor_id=None)  # fix it
    fixed = reconciliation.reconcile(db, RUN_DATE, now=NOW + timedelta(hours=2))
    assert fixed.id == first.id and fixed.status == "balanced"
    assert (
        db.execute(text("SELECT count(*) FROM reconciliation_runs WHERE run_date = :d"), {"d": RUN_DATE}).scalar_one()
        == 1
    )
    assert ledger.post_payment(db, unposted) is None


def test_different_findings_email_again(db: Session, user: int, admins: list[str]) -> None:
    make_payment(db, make_order(db, user, net_cents=1000), 1000)
    reconciliation.reconcile(db, RUN_DATE, now=NOW)
    make_payment(db, make_order(db, user, net_cents=2000), 2000)
    reconciliation.reconcile(db, RUN_DATE, now=NOW)
    assert len(reconciliation_emails(db)) == 2 * len(admins)


def test_run_now_rejects_future_days_and_audits(db: Session, user: int) -> None:
    with pytest.raises(AppError) as exc:
        reconciliation.run_now(db, date(2026, 3, 12), now=datetime(2026, 3, 11, 23, tzinfo=UTC), actor_id=None)
    assert exc.value.code == "date_in_future"
    out = reconciliation.run_now(db, RUN_DATE, now=NOW, actor_id=user)
    (row,) = audits(db, "ledger.reconciliation_run")
    assert row.actor_id == user and row.entity_id == out.id


def test_daily_job_reconciles_the_previous_day(db: Session, user: int, admins: list[str]) -> None:
    make_payment(db, make_order(db, user, net_cents=1000), 1000)
    handler = get_handler("ledger_reconciliation")
    assert handler is not None
    job_time = DAY + timedelta(days=1, minutes=5)
    handler(db, {"bucket": int(job_time.timestamp()) // 86_400}, FrozenClock(job_time + timedelta(hours=7)))
    row = db.execute(text("SELECT status FROM reconciliation_runs WHERE run_date = :d"), {"d": RUN_DATE}).one()
    assert row.status == "mismatched"


def test_list_runs_pages_by_date(db: Session) -> None:
    for offset in range(3):
        reconciliation.reconcile(db, date(2020, 1, 1) + timedelta(days=offset), now=NOW)
    first = reconciliation.list_runs(db, status=None, after=None, limit=2)
    second = reconciliation.list_runs(db, status=None, after=first.next_cursor, limit=2)
    dates = [r.run_date for r in first.items + second.items if r.run_date.year == 2020]
    assert dates == [date(2020, 1, 3), date(2020, 1, 2), date(2020, 1, 1)]
    with pytest.raises(AppError):
        reconciliation.list_runs(db, status=None, after="bm90LWEtZGF0ZQ", limit=2)


def test_day_boundary_a_payment_at_23_59_59_999_belongs_to_that_day_and_one_at_midnight_to_the_next(
    db: Session, user: int, admins: list[str]
) -> None:
    last_moment = datetime(2026, 3, 10, 23, 59, 59, 999_000, tzinfo=UTC)
    very_last = datetime(2026, 3, 10, 23, 59, 59, 999_999, tzinfo=UTC)
    midnight = datetime(2026, 3, 11, 0, 0, tzinfo=UTC)
    late = pay(db, make_order(db, user, net_cents=1000), 1000, at=last_moment)
    pay(db, make_order(db, user, net_cents=50), 50, at=very_last)
    pay(db, make_order(db, user, net_cents=2000), 2000, at=midnight)
    refund(db, late, 300, at=midnight)

    day = reconciliation.reconcile(db, date(2026, 3, 10), now=NOW + timedelta(days=1))
    assert day.status == "balanced", day.summary.mismatches
    assert day.summary.counts.model_dump() == {"payments": 2, "refunds": 0, "postings": 2}
    assert day.summary.providers[0].ledger_cents == 1050

    nxt = reconciliation.reconcile(db, date(2026, 3, 11), now=NOW + timedelta(days=1))
    assert nxt.status == "balanced", nxt.summary.mismatches
    assert nxt.summary.counts.model_dump() == {"payments": 1, "refunds": 1, "postings": 2}
    (fake,) = nxt.summary.providers
    assert (fake.payments_cents, fake.refunds_cents, fake.ledger_cents) == (2000, 300, 1700)
    assert reconciliation_emails(db) == []


def test_day_boundary_a_posting_dated_across_midnight_is_a_timing_mismatch_on_both_days(
    db: Session, user: int, admins: list[str]
) -> None:
    """The payment succeeded at 23:59:59.999 but its transaction says 00:00:00 next day."""
    payment = make_payment(
        db, make_order(db, user, net_cents=1000), 1000, at=datetime(2026, 3, 10, 23, 59, 59, 999_000, tzinfo=UTC)
    )
    ledger.post_payment(db, payment)
    db.execute(
        text("UPDATE payments SET updated_at = :at WHERE id = :id"),
        {"at": datetime(2026, 3, 11, 0, 0, tzinfo=UTC), "id": payment},
    )
    # The row now says midnight; the ledger kept 23:59:59.999.
    day = reconciliation.reconcile(db, date(2026, 3, 10), now=NOW + timedelta(days=1))
    nxt = reconciliation.reconcile(db, date(2026, 3, 11), now=NOW + timedelta(days=1))
    assert "timing_mismatch" in kinds(day) and "cash_mismatch" in kinds(day)
    assert "timing_mismatch" in kinds(nxt) and "cash_mismatch" in kinds(nxt)


def test_multi_provider_reconciliation_pins_the_mismatch_on_the_right_providers(
    db: Session, user: int, admins: list[str]
) -> None:
    pay(db, make_order(db, user, net_cents=10_000, tax_cents=725), 10_725, provider="stripe")
    paypal = pay(db, make_order(db, user, net_cents=4000), 4000, provider="paypal")
    refund(db, paypal, 1500, at=DAY + timedelta(hours=2))
    pay(db, make_order(db, user, net_cents=999), 999, provider="fake")
    # Posted through cash:stripe, but the payment row says paypal took the money.
    misrouted = pay(db, make_order(db, user, net_cents=2500), 2500, provider="stripe")
    db.execute(text("UPDATE payments SET provider = 'paypal' WHERE id = :id"), {"id": misrouted})

    run = reconciliation.reconcile(db, RUN_DATE, now=NOW)
    assert run.status == "mismatched"
    providers = {p.provider: p for p in run.summary.providers}
    assert set(providers) == {"fake", "paypal", "stripe"}
    assert (providers["stripe"].expected_cents, providers["stripe"].ledger_cents) == (10_725, 13_225)
    assert (providers["paypal"].payments_cents, providers["paypal"].refunds_cents) == (6500, 1500)
    assert (providers["paypal"].expected_cents, providers["paypal"].ledger_cents) == (5000, 2500)
    assert providers["fake"].difference_cents == 0

    cash = {m.provider: m for m in run.summary.mismatches if m.kind == "cash_mismatch"}
    assert set(cash) == {"stripe", "paypal"}  # fake is fine and isn't reported
    assert (cash["stripe"].expected_cents, cash["stripe"].actual_cents) == (10_725, 13_225)
    (amount,) = [m for m in run.summary.mismatches if m.kind == "amount_mismatch"]
    assert (amount.source_id, amount.provider) == (misrouted, "paypal")
