"""Admin ledger routes: /admin/ledger/*."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock, get_clock
from tests.factories import login, make_user
from tests.factories.ledger import DAY, audits, make_order, make_payment, make_refund, pay, refund

BASE = "/api/v1/admin/ledger"
TAX = "liability:sales_tax_payable"


@pytest.fixture
def admin(client: TestClient, db: Session) -> TestClient:
    login(client, db, make_user(db, role="admin"))
    client.app.dependency_overrides[get_clock] = lambda: FrozenClock(DAY + timedelta(days=2))  # type: ignore[attr-defined]
    return client


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db)


def by_code(items: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    return {str(i["code"]): i for i in items}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/accounts"),
        ("get", "/trial-balance"),
        ("get", "/transactions"),
        ("get", "/reconciliations"),
        ("post", "/backfill"),
        ("post", "/reconciliations/run"),
    ],
)
def test_routes_require_an_admin(client: TestClient, db: Session, method: str, path: str) -> None:
    body = {"json": {"date": "2026-03-10"}} if method == "post" else {}
    assert getattr(client, method)(BASE + path, **body).status_code == 401
    login(client, db, make_user(db))
    res = getattr(client, method)(BASE + path, **body)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "forbidden"


def test_accounts_with_balances(admin: TestClient, db: Session, user: int) -> None:
    payment = pay(db, make_order(db, user, net_cents=10_000, tax_cents=725), 10_725, provider="stripe")
    refund(db, payment, 5000)
    res = admin.get(f"{BASE}/accounts")
    assert res.status_code == 200
    accounts = by_code(res.json())
    assert accounts["cash:stripe"] == {
        **accounts["cash:stripe"],
        "type": "asset",
        "normal_side": "debit",
        "contra": False,
        "currency": "USD",
        "debits_cents": 10_725,
        "credits_cents": 5000,
        "balance_cents": 5725,
        "normal_balance_cents": 5725,
    }
    assert accounts["revenue:checkout"]["balance_cents"] == -10_000
    assert accounts["revenue:checkout"]["normal_balance_cents"] == 10_000
    assert accounts["refunds"]["normal_side"] == "debit" and accounts["refunds"]["contra"] is True
    assert accounts["refunds"]["normal_balance_cents"] == 4662
    assert accounts[TAX]["normal_balance_cents"] == 725 - 338


def test_trial_balance_sums_to_zero(admin: TestClient, db: Session, user: int) -> None:
    p1 = pay(db, make_order(db, user, net_cents=10_000, tax_cents=725), 10_725, provider="stripe")
    pay(db, make_order(db, user, net_cents=999, tax_cents=80, kind="renewal", price_kinds=["recurring"]), 1079)
    pay(db, make_order(db, user, net_cents=1000, tax_cents=80), 1000)  # short: suspense
    refund(db, p1, 3333)
    res = admin.get(f"{BASE}/trial-balance")
    assert res.status_code == 200
    body = res.json()
    assert body["balanced"] is True
    assert body["total_debits_cents"] == body["total_credits_cents"] > 0
    assert sum(line["debit_cents"] - line["credit_cents"] for line in body["lines"]) == 0
    lines = by_code(body["lines"])
    assert lines["suspense"]["debit_cents"] == 80
    assert lines["revenue:subscriptions"]["credit_cents"] >= 999
    assert all(line["debit_cents"] == 0 or line["credit_cents"] == 0 for line in body["lines"])


def test_trial_balance_as_of_excludes_later_transactions(admin: TestClient, db: Session, user: int) -> None:
    pay(db, make_order(db, user, net_cents=1000), 1000, provider="paypal", at=DAY)
    pay(db, make_order(db, user, net_cents=2000), 2000, provider="paypal", at=DAY + timedelta(days=1))
    before = admin.get(f"{BASE}/trial-balance", params={"as_of": (DAY + timedelta(hours=1)).isoformat()}).json()
    after = admin.get(f"{BASE}/trial-balance").json()
    assert by_code(before["lines"])["cash:paypal"]["debit_cents"] == 1000
    assert by_code(after["lines"])["cash:paypal"]["debit_cents"] == 3000
    assert before["balanced"] and after["balanced"]
    assert before["as_of"].startswith("2026-03-10T13:00:00")


def test_trial_balance_known_at_reproduces_a_past_report_after_a_backfill(
    admin: TestClient, db: Session, user: int
) -> None:
    """as_of is by occurred_at, so a backfill restates the past; known_at (created_at) gives
    the trial balance exactly as it read before the backfill."""
    pay(db, make_order(db, user, net_cents=1000), 1000, at=DAY)  # accounts now exist
    reported_at = DAY + timedelta(hours=1)
    # A transaction posted at the time, inserted with its real created_at.
    on_time = make_payment(db, make_order(db, user, net_cents=500), 500, at=DAY)
    tx = db.execute(
        text(
            "INSERT INTO ledger_transactions (description, source_type, source_id, occurred_at, created_at)"
            " VALUES ('on time', 'payment', :p, :at, :at) RETURNING id"
        ),
        {"p": on_time, "at": DAY + timedelta(minutes=5)},
    ).scalar_one()
    db.execute(
        text(
            "INSERT INTO ledger_entries (transaction_id, account_id, amount_cents)"
            " SELECT :tx, id, CASE code WHEN 'cash:fake' THEN 500 ELSE -500 END FROM ledger_accounts"
            " WHERE code IN ('cash:fake', 'revenue:checkout')"
        ),
        {"tx": tx},
    )
    # The first payment was posted "now" (created_at = the test transaction's time), i.e. a backfill.
    restated = admin.get(f"{BASE}/trial-balance", params={"as_of": reported_at.isoformat()}).json()
    as_reported = admin.get(
        f"{BASE}/trial-balance", params={"as_of": reported_at.isoformat(), "known_at": reported_at.isoformat()}
    ).json()
    assert by_code(restated["lines"])["cash:fake"]["debit_cents"] == 1500
    assert by_code(as_reported["lines"])["cash:fake"]["debit_cents"] == 500
    assert as_reported["known_at"].startswith("2026-03-10T13:00:00") and restated["known_at"] is None
    assert restated["balanced"] and as_reported["balanced"]


def test_trial_balance_without_as_of_reports_now(admin: TestClient, db: Session, user: int) -> None:
    pay(db, make_order(db, user, net_cents=1000), 1000, at=DAY)
    body = admin.get(f"{BASE}/trial-balance").json()
    assert body["as_of"].startswith((DAY + timedelta(days=2)).date().isoformat())
    assert by_code(body["lines"])["cash:fake"]["debit_cents"] == 1000


def test_backfill_reports_failures_in_its_response(
    admin: TestClient, db: Session, user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import ledger

    bad = make_payment(db, make_order(db, user, net_cents=900, kind="invoice", price_kinds=["usage"]), 900)
    make_payment(db, make_order(db, user, net_cents=100), 100)

    def rule(order_kind: str, price_kinds: object) -> str:
        if order_kind == "invoice":
            raise ValueError("simulated")
        return "revenue:checkout"

    monkeypatch.setattr(ledger, "revenue_account", rule)
    res = admin.post(f"{BASE}/backfill")
    assert res.status_code == 200
    body = res.json()
    assert body["payments_posted"] == 1 and len(body["transaction_ids"]) == 1
    assert body["failed"] == [{"source_type": "payment", "source_id": bad, "error": "simulated"}]


def test_trial_balance_rejects_a_bad_currency(admin: TestClient) -> None:
    res = admin.get(f"{BASE}/trial-balance", params={"currency": "usd"})
    assert res.status_code == 422
    assert res.json()["error"]["field"] == "currency"


def test_transactions_with_entries_filter_and_pages(admin: TestClient, db: Session, user: int) -> None:
    payments = [pay(db, make_order(db, user, net_cents=100 * (i + 1)), 100 * (i + 1)) for i in range(3)]
    refund_id = refund(db, payments[0], 50)

    res = admin.get(f"{BASE}/transactions", params={"source_type": "refund"})
    assert res.status_code == 200
    (tx,) = res.json()["items"]
    assert (tx["source_type"], tx["source_id"]) == ("refund", refund_id)
    assert {(e["account_code"], e["side"], e["amount_cents"]) for e in tx["entries"]} == {
        ("cash:fake", "credit", -50),
        ("refunds", "debit", 50),
    }
    assert tx["entries"][0]["currency"] == "USD"

    first = admin.get(f"{BASE}/transactions", params={"source_type": "payment", "limit": 2}).json()
    assert [t["source_id"] for t in first["items"]] == [payments[2], payments[1]]
    assert first["next_cursor"]
    second = admin.get(
        f"{BASE}/transactions", params={"source_type": "payment", "limit": 2, "after": first["next_cursor"]}
    ).json()
    assert [t["source_id"] for t in second["items"]] == [payments[0]]
    assert second["next_cursor"] is None
    assert sum(e["amount_cents"] for e in second["items"][0]["entries"]) == 0


def test_transactions_reject_a_bad_cursor(admin: TestClient) -> None:
    res = admin.get(f"{BASE}/transactions", params={"after": "not-a-cursor"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "invalid_cursor"


def test_backfill_posts_missing_history_once_and_is_audited(admin: TestClient, db: Session, user: int) -> None:
    payment = make_payment(db, make_order(db, user, net_cents=1000, tax_cents=50), 1050)
    make_refund(db, payment, 525)
    first = admin.post(f"{BASE}/backfill")
    assert first.status_code == 200
    assert first.json()["payments_posted"] == 1 and first.json()["refunds_posted"] == 1
    assert len(first.json()["transaction_ids"]) == 2
    second = admin.post(f"{BASE}/backfill").json()
    assert second == {"payments_posted": 0, "refunds_posted": 0, "transaction_ids": [], "failed": []}
    rows = audits(db, "ledger.backfill")
    assert len(rows) == 2 and rows[0].actor_id is not None


def test_run_reconciliation_and_list_runs(admin: TestClient, db: Session, user: int) -> None:
    pay(db, make_order(db, user, net_cents=1000), 1000)
    make_payment(db, make_order(db, user, net_cents=400), 400, at=DAY - timedelta(days=1))  # unposted

    ok = admin.post(f"{BASE}/reconciliations/run", json={"date": str(DAY.date())})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert (body["run_date"], body["status"]) == (str(DAY.date()), "balanced")
    assert body["summary"]["providers"][0]["ledger_cents"] == 1000
    assert body["summary"]["mismatches"] == []

    bad = admin.post(f"{BASE}/reconciliations/run", json={"date": str((DAY - timedelta(days=1)).date())}).json()
    assert bad["status"] == "mismatched"
    assert {m["kind"] for m in bad["summary"]["mismatches"]} == {"missing_posting", "cash_mismatch"}

    runs = admin.get(f"{BASE}/reconciliations").json()
    assert [r["run_date"] for r in runs["items"]][:2] == [str(DAY.date()), str((DAY - timedelta(days=1)).date())]
    mismatched = admin.get(f"{BASE}/reconciliations", params={"status": "mismatched"}).json()
    assert [r["status"] for r in mismatched["items"]] == ["mismatched"]
    assert len(audits(db, "ledger.reconciliation_run")) == 2
    assert len(audits(db, "ledger.reconciliation_mismatched")) == 1


def test_run_reconciliation_validates_the_date(admin: TestClient) -> None:
    future = admin.post(f"{BASE}/reconciliations/run", json={"date": str((DAY + timedelta(days=3)).date())})
    assert future.status_code == 400
    assert future.json()["error"] == {
        "code": "date_in_future",
        "message": "Only today or past days can be reconciled",
        "field": "date",
    }
    missing = admin.post(f"{BASE}/reconciliations/run", json={})
    assert missing.status_code == 422
    garbage = admin.post(f"{BASE}/reconciliations/run", json={"date": "yesterday"})
    assert garbage.status_code == 422


def test_reconciliations_reject_a_bad_status(admin: TestClient) -> None:
    assert admin.get(f"{BASE}/reconciliations", params={"status": "maybe"}).status_code == 422


def test_openapi_operation_ids(client: TestClient) -> None:
    spec = client.get("/api/v1/openapi.json").json()
    ops = {op["operationId"] for path, item in spec["paths"].items() if path.startswith(BASE) for op in item.values()}
    assert ops == {
        "listLedgerAccounts",
        "getTrialBalance",
        "listLedgerTransactions",
        "backfillLedger",
        "listReconciliationRuns",
        "runReconciliation",
    }


def test_no_writes_from_reads(admin: TestClient, db: Session) -> None:
    before = db.execute(text("SELECT count(*) FROM audit_log")).scalar_one()
    for path in ("/accounts", "/trial-balance", "/transactions", "/reconciliations"):
        assert admin.get(BASE + path).status_code == 200
    assert db.execute(text("SELECT count(*) FROM audit_log")).scalar_one() == before
