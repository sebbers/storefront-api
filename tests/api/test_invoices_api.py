"""API: POST /admin/invoices/run, GET /admin/invoices, GET /admin/invoices/{id}."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.tiers import Period, period_containing
from app.payments.fake import FakeProvider
from tests.factories import login, make_user
from tests.factories.auth import freeze
from tests.factories.commerce import emails, make_fake, provider_override
from tests.factories.usage import STANDARD_TIERS, add_card, add_event, make_meter

API = "/api/v1/admin/invoices"


@pytest.fixture
def fake(client: TestClient) -> Iterator[FakeProvider]:
    f = make_fake()
    with provider_override(client, f):
        yield f


@pytest.fixture
def now(client: TestClient) -> datetime:
    return freeze(client, datetime.now(UTC)).now()


@pytest.fixture
def last_month(now: datetime) -> Period:
    return period_containing(now).previous()


@pytest.fixture
def admin(client: TestClient, db: Session, now: datetime) -> int:
    uid = make_user(db, role="admin")
    login(client, db, uid)
    return uid


@pytest.fixture
def billed(db: Session, last_month: Period) -> tuple[int, int]:
    """(paying customer, customer without a card), each with usage last month."""
    meter = make_meter(db, key="api.calls", name="API calls", tiers=STANDARD_TIERS, product_name="Acme API")
    payer = make_user(db, email="payer@example.com")
    add_card(db, payer)
    add_event(db, payer, meter, 6000, last_month.start + timedelta(days=2))
    add_event(db, payer, meter, 6000, last_month.start + timedelta(days=9))
    nocard = make_user(db, email="nocard@example.com")
    add_event(db, nocard, meter, 2000, last_month.start + timedelta(days=3))
    return payer, nocard


def test_admin_only(client: TestClient, db: Session, now: datetime) -> None:
    assert client.get(API).status_code == 401
    login(client, db, make_user(db))
    assert client.get(API).status_code == 403
    assert client.post(f"{API}/run", json={"period": "2026-01"}).status_code == 403
    assert client.get(f"{API}/1").status_code == 403


def test_run_is_idempotent(
    client: TestClient, db: Session, admin: int, fake: FakeProvider, billed: tuple[int, int], last_month: Period
) -> None:
    res = client.post(f"{API}/run", json={"period": str(last_month)})
    assert res.status_code == 200, res.text
    first = res.json()
    assert first["period"] == str(last_month)
    assert datetime.fromisoformat(first["period_start"]) == last_month.start
    assert (first["customers"], first["invoices_created"], first["charged"], first["payment_failed"]) == (2, 2, 1, 1)

    second = client.post(f"{API}/run", json={"period": str(last_month)}).json()
    # Nothing new is billed or charged. The card-less customer's invoice is tried again (it
    # never reached the provider, so a card added since would be charged), still fails, and
    # is not emailed about twice.
    assert (second["invoices_created"], second["charged"], second["payment_failed"]) == (0, 0, 1)
    assert fake.count("charge") == 1
    assert len(emails(db, "invoice_payment_failed")) == 1
    assert db.execute(text("SELECT count(*) FROM invoices")).scalar_one() == 2
    runs = db.execute(text("SELECT actor_id, after FROM audit_log WHERE action = 'invoice.run' ORDER BY id")).all()
    assert [r.actor_id for r in runs] == [admin, admin]
    assert runs[0].after["invoices_created"] == 2


def test_run_rejects_a_month_that_is_not_over(
    client: TestClient, admin: int, fake: FakeProvider, now: datetime
) -> None:
    res = client.post(f"{API}/run", json={"period": str(period_containing(now))})
    assert (res.status_code, res.json()["error"]["code"], res.json()["error"]["field"]) == (
        422,
        "period_not_over",
        "period",
    )


@pytest.mark.parametrize("period", ["2026-13", "2026-1", "nope", "1999-12"])
def test_run_rejects_malformed_periods(client: TestClient, admin: int, fake: FakeProvider, period: str) -> None:
    res = client.post(f"{API}/run", json={"period": period})
    assert res.status_code == 422


def test_list_and_filter(
    client: TestClient, db: Session, admin: int, fake: FakeProvider, billed: tuple[int, int], last_month: Period
) -> None:
    payer, nocard = billed
    client.post(f"{API}/run", json={"period": str(last_month)})

    items = client.get(API).json()["items"]
    assert [i["user_id"] for i in items] == [nocard, payer]  # newest first
    paid = client.get(API, params={"status": "paid"}).json()["items"]
    assert [(i["user_email"], i["status"]) for i in paid] == [("payer@example.com", "paid")]
    assert paid[0]["subtotal_cents"] == 9000 * 2 + 2000
    assert paid[0]["total_cents"] == 20_000
    assert paid[0]["currency"] == "USD"
    assert paid[0]["order_number"].startswith("SF-")
    open_ = client.get(API, params={"status": "open", "user_id": nocard}).json()["items"]
    assert [i["user_id"] for i in open_] == [nocard]
    assert client.get(API, params={"status": "open", "user_id": payer}).json()["items"] == []

    page1 = client.get(API, params={"limit": 1}).json()
    page2 = client.get(API, params={"limit": 1, "after": page1["next_cursor"]}).json()
    assert [i["user_id"] for i in page1["items"] + page2["items"]] == [nocard, payer]
    assert page2["next_cursor"] is None
    assert client.get(API, params={"status": "bogus"}).status_code == 422


def test_detail(
    client: TestClient, db: Session, admin: int, fake: FakeProvider, billed: tuple[int, int], last_month: Period
) -> None:
    payer, _ = billed
    client.post(f"{API}/run", json={"period": str(last_month)})
    (invoice_id,) = db.execute(text("SELECT id FROM invoices WHERE user_id = :u"), {"u": payer}).scalars()
    res = client.get(f"{API}/{invoice_id}")
    assert res.status_code == 200, res.text
    d = res.json()
    assert (d["status"], d["events_count"]) == ("paid", 2)
    (line,) = d["lines"]
    assert (line["meter_key"], line["quantity"], line["amount_cents"], line["events_count"]) == (
        "api.calls",
        12_000,
        20_000,
        2,
    )
    (month,) = line["tier_detail"]
    assert (month["period"], month["events"], month["quantity"], month["amount_cents"]) == (
        str(last_month),
        2,
        12_000,
        20_000,
    )
    assert [t["units"] for t in month["tiers"]] == [1000, 9000, 2000]
    assert d["order"]["status"] == "paid"
    assert d["order"]["total_cents"] == 20_000
    assert [p["status"] for p in d["order"]["payments"]] == ["succeeded"]


def test_detail_of_a_zero_invoice_has_no_order(
    client: TestClient, db: Session, admin: int, fake: FakeProvider, last_month: Period
) -> None:
    meter = make_meter(db, key="free.calls", tiers=[{"up_to": None, "unit_cents": 0}])
    user = make_user(db)
    add_event(db, user, meter, 10, last_month.start)
    assert client.post(f"{API}/run", json={"period": str(last_month)}).json()["zero_amount"] == 1
    (invoice_id,) = db.execute(text("SELECT id FROM invoices WHERE user_id = :u"), {"u": user}).scalars()
    d = client.get(f"{API}/{invoice_id}").json()
    assert (d["status"], d["order"], d["order_number"], d["total_cents"]) == ("paid", None, None, 0)


def test_unknown_invoice_is_404(client: TestClient, admin: int) -> None:
    res = client.get(f"{API}/999999999")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "invoice_not_found")


def test_openapi_operation_ids(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    ops = {
        (method.upper(), path): op["operationId"]
        for path, item in paths.items()
        for method, op in item.items()
        if "usage" in path or "meters" in path or "invoices" in path
    }
    assert ops == {
        ("POST", "/api/v1/usage/events"): "recordUsageEvent",
        ("POST", "/api/v1/usage/events/batch"): "recordUsageEvents",
        ("GET", "/api/v1/account/usage"): "getAccountUsage",
        ("GET", "/api/v1/admin/meters"): "adminListMeters",
        ("POST", "/api/v1/admin/meters"): "adminCreateMeter",
        ("GET", "/api/v1/admin/meters/{meter_id}"): "adminGetMeter",
        ("PATCH", "/api/v1/admin/meters/{meter_id}"): "adminUpdateMeter",
        ("DELETE", "/api/v1/admin/meters/{meter_id}"): "adminDeleteMeter",
        ("POST", "/api/v1/admin/invoices/run"): "adminRunInvoices",
        ("GET", "/api/v1/admin/invoices"): "adminListInvoices",
        ("GET", "/api/v1/admin/invoices/{invoice_id}"): "adminGetInvoice",
        ("GET", "/api/v1/account/invoices"): "listAccountInvoices",
        ("POST", "/api/v1/account/invoices/{invoice_id}/pay"): "payAccountInvoice",
    }


def test_invoice_paid_by_the_providers_webhook(
    client: TestClient, db: Session, admin: int, fake: FakeProvider, last_month: Period
) -> None:
    """The off-session charge needs 3-D Secure: the invoice stays open. The customer confirms,
    the provider sends payment_intent.succeeded, the webhook job pays the order, and the
    order.paid subscriber marks the invoice paid."""
    from tests.factories.commerce import run_jobs, send_webhook

    meter = make_meter(db, key="api.calls", tiers=STANDARD_TIERS)
    user = make_user(db)
    add_card(db, user, "pm_card_authentication_required")
    add_event(db, user, meter, 6000, last_month.start + timedelta(days=1))
    assert client.post(f"{API}/run", json={"period": str(last_month)}).json()["payment_failed"] == 1
    invoice = db.execute(text("SELECT * FROM invoices WHERE user_id = :u"), {"u": user}).one()
    assert invoice.status == "open"
    payment = db.execute(text("SELECT * FROM payments WHERE order_id = :o"), {"o": invoice.order_id}).one()
    assert payment.status == "requires_action"

    obj = {
        "id": payment.provider_payment_id,
        "object": "payment_intent",
        "amount": int(payment.amount_cents),
        "currency": "usd",
        "metadata": {"order_id": str(invoice.order_id)},
    }
    assert send_webhook(client, fake, "payment_intent.succeeded", obj).status_code == 200
    run_jobs(db, kinds={"process_webhook"})
    assert db.execute(text("SELECT status FROM invoices WHERE id = :i"), {"i": invoice.id}).scalar() == "paid"
    assert db.execute(text("SELECT status FROM orders WHERE id = :o"), {"o": invoice.order_id}).scalar() == "paid"
