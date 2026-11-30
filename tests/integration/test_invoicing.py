"""services/invoicing: the monthly invoice run, its idempotency, charging and its failure modes."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.tiers import Period, period_containing
from app.errors import AppError
from app.payments.fake import FakeProvider
from app.payments.provider import ProviderError
from app.services import fulfilment, invoicing
from tests.factories import make_user
from tests.factories.commerce import emails, jobs_of, make_fake, run_jobs
from tests.factories.usage import (
    FLAT_10C,
    STANDARD_TIERS,
    add_card,
    add_event,
    invoices_of,
    items_of,
    lines_of,
    make_meter,
    order_of,
    payments_of,
)

OCT = Period(2026, 10)
NOV = Period(2026, 11)
AFTER_OCT = datetime(2026, 11, 1, 1, 0, tzinfo=UTC)
AFTER_NOV = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
ADDRESS = {
    "line1": "1 Main St",
    "line2": "",
    "city": "Springfield",
    "region": "CA",
    "postal_code": "94000",
    "country": "US",
}


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db, email="metered@example.com", name="Meg Metered")


@pytest.fixture
def api_meter(db: Session) -> int:
    return make_meter(db, key="api.calls", name="API calls", unit="call", tiers=STANDARD_TIERS, product_name="Acme API")


def run(db: Session, fake: FakeProvider, period: Period = OCT, now: datetime = AFTER_OCT) -> invoicing.RunSummary:
    return invoicing.run(db, fake, period=period, now=now)


def oct_day(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 10, day, hour, tzinfo=UTC)


def give_billing_address(db: Session, user_id: int) -> None:
    db.execute(
        text(
            "INSERT INTO orders (user_id, kind, status, subtotal_cents, total_cents, billing_address)"
            " VALUES (:u, 'checkout', 'canceled', 0, 0, CAST(:a AS jsonb))"
        ),
        {"u": user_id, "a": json.dumps(ADDRESS)},
    )


# ---------------------------------------------------------------- the happy path


def test_run_invoices_usage_and_charges_the_default_card(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    add_card(db, user, "pm_card_visa")
    give_billing_address(db, user)
    add_event(db, user, api_meter, 10_000, oct_day(1, 0))  # first instant-ish of the period
    add_event(db, user, api_meter, 2_345, oct_day(31, 23))
    nov_event = add_event(db, user, api_meter, 777, datetime(2026, 11, 1, 0, 0, tzinfo=UTC))  # next period

    summary = run(db, fake)

    assert (summary.customers, summary.invoices_created, summary.charged) == (1, 1, 1)
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "paid"
    assert (invoice.period_start, invoice.period_end) == (OCT.start, OCT.end)
    assert invoice.subtotal_cents == 9000 * 2 + 2345
    assert invoice.finalized_at == AFTER_OCT

    (line,) = lines_of(db, invoice.id)
    assert (line.meter_id, line.quantity, line.amount_cents) == (api_meter, 12_345, 20_345)
    (month,) = line.tier_detail
    assert {k: v for k, v in month.items() if k != "tiers"} == {
        "period": "2026-10",
        "events": 2,
        "total": 12_345,
        "peak": 10_000,
        "already_billed": 0,
        "quantity": 12_345,
        "amount_cents": 20_345,
    }
    assert [t["units"] for t in month["tiers"]] == [1000, 9000, 2345]
    assert month["tiers"][1] == {
        "from_unit": 1001,
        "up_to": 10_000,
        "unit_cents": 2,
        "units": 9000,
        "amount_cents": 18_000,
    }

    order = order_of(db, invoice.order_id)
    assert (order.kind, order.status, order.subtotal_cents, order.total_cents) == ("invoice", "paid", 20_345, 20_345)
    assert order.billing_address == ADDRESS
    (item,) = items_of(db, order.id)
    assert item.product_name == "Acme API: API calls (12345 call)"
    assert (item.price_kind, item.price_id, item.unit_amount_cents, item.quantity) == ("usage", None, 20_345, 1)
    assert item.delivers_license_key is False

    (payment,) = payments_of(db, order.id)
    assert (payment.status, payment.amount_cents, payment.provider) == ("succeeded", 20_345, "fake")
    assert fake.count("charge") == 1
    charge = [c for c in fake.calls if c[0] == "charge_off_session"]
    assert charge == [("charge_off_session", {"amount_cents": 20_345, "pm": "pm_card_visa"})]
    attempt_id = db.execute(text("SELECT id FROM charge_attempts WHERE order_id = :o"), {"o": order.id}).scalar_one()
    assert ("charge", f"order:{order.id}:attempt:{attempt_id}") in fake._by_key

    attached = db.execute(
        text("SELECT id, invoice_id FROM usage_events WHERE user_id = :u ORDER BY id"), {"u": user}
    ).all()
    assert [(r.id == nov_event, r.invoice_id) for r in attached] == [
        (False, invoice.id),
        (False, invoice.id),
        (True, None),
    ]
    # Seam with commerce2: mark_order_paid sends no receipt for invoice orders, so usage's
    # order.paid handling sends exactly one invoice receipt (and no generic checkout receipt).
    assert len(emails(db, "invoice_receipt")) == 1
    assert emails(db, "receipt") == []
    actions = (
        db.execute(
            text("SELECT action FROM audit_log WHERE entity_type = 'invoice' AND entity_id = :i ORDER BY id"),
            {"i": invoice.id},
        )
        .scalars()
        .all()
    )
    assert actions == ["invoice.finalized", "invoice.charge", "invoice.paid"]


def test_one_order_item_per_meter_and_inactive_meters_still_bill(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    add_card(db, user)
    storage = make_meter(
        db, key="storage.gb", name="Storage", unit="GB", aggregation="max", tiers=FLAT_10C, product_name="Acme Storage"
    )
    add_event(db, user, api_meter, 1500, oct_day(3))
    add_event(db, user, storage, 40, oct_day(4))
    db.execute(text("UPDATE meters SET active = false WHERE id = :m"), {"m": storage})

    run(db, fake)

    (invoice,) = invoices_of(db, user)
    assert [(ln.meter_id, ln.amount_cents) for ln in lines_of(db, invoice.id)] == [(api_meter, 1000), (storage, 400)]
    items = items_of(db, invoice.order_id)
    assert [(i.product_name, i.unit_amount_cents) for i in items] == [
        ("Acme API: API calls (1500 call)", 1000),
        ("Acme Storage: Storage (40 GB)", 400),
    ]
    assert order_of(db, invoice.order_id).total_cents == 1400


# ---------------------------------------------------------------- idempotency


def test_invoice_run_twice_creates_one_invoice_and_charges_once(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    first = run(db, fake)
    second = run(db, fake, now=AFTER_OCT + timedelta(hours=1))

    assert (first.invoices_created, first.charged) == (1, 1)
    assert (second.customers, second.invoices_created, second.charged) == (0, 0, 0)
    (invoice,) = invoices_of(db, user)
    assert fake.count("charge") == 1
    assert len(payments_of(db, invoice.order_id)) == 1
    assert len(emails(db, "invoice_receipt")) == 1


def test_crash_between_charge_and_recording_does_not_double_charge(
    db: Session, fake: FakeProvider, user: int, api_meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process dies after the provider charged the card but before step 3 committed. The
    rerun charges with the same idempotency key, gets the same charge back, and records it."""
    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    real_record = invoicing.record_charge

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise SystemExit("worker killed")

    monkeypatch.setattr(invoicing, "record_charge", crash)
    with pytest.raises(SystemExit):
        run(db, fake)
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "open"
    assert payments_of(db, invoice.order_id) == []
    assert fake.count("charge") == 1

    monkeypatch.setattr(invoicing, "record_charge", real_record)
    summary = run(db, fake, now=AFTER_OCT + timedelta(minutes=5))

    assert summary.charged == 1
    assert fake.count("charge") == 1  # the replay returned the original charge
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "paid"
    (payment,) = payments_of(db, invoice.order_id)
    assert payment.status == "succeeded"
    assert len([c for c in fake.calls if c[0] == "charge_off_session"]) == 2  # two calls, one charge


def test_provider_error_leaves_the_invoice_for_the_next_run(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    fake.fail_next = ProviderError("api_connection_error", "Network down")
    summary = run(db, fake)
    assert (summary.invoices_created, summary.errors, summary.charged) == (1, 1, 0)
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "open"
    assert emails(db, "invoice_payment_failed") == []

    again = run(db, fake)
    assert (again.invoices_created, again.charged) == (0, 1)
    assert invoices_of(db, user)[0].status == "paid"
    assert fake.count("charge") == 1


def test_charge_recorded_by_a_webhook_first_is_not_paid_twice(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    """record_charge after the order was already paid (e.g. by the provider's webhook) only
    adds nothing: no second fulfilment, no second receipt."""
    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    run(db, fake)
    (invoice,) = invoices_of(db, user)
    inv = invoicing.repo.get_invoice(db, invoice.id)
    order = invoicing.orders_repo.get(db, invoice.order_id)
    assert inv is not None and order is not None
    replay = fake.charge_off_session(
        amount_cents=order.total_cents,
        currency="USD",
        customer_id="cus_x",
        payment_method_id="pm_card_visa",
        idempotency_key=f"order:{order.id}:attempt:"
        + str(db.execute(text("SELECT id FROM charge_attempts WHERE order_id = :o"), {"o": order.id}).scalar_one()),
        metadata={},
    )
    assert invoicing.record_charge(db, fake, inv, order, replay, now=AFTER_OCT) == "charged"
    assert len(payments_of(db, order.id)) == 1
    assert len(emails(db, "invoice_receipt")) == 1


# ---------------------------------------------------------------- aggregation and amounts


def test_max_aggregation_bills_the_peak(db: Session, fake: FakeProvider, user: int) -> None:
    add_card(db, user)
    seats = make_meter(
        db,
        key="seats.peak",
        name="Seats",
        unit="seat",
        aggregation="max",
        tiers=[{"up_to": 5, "unit_cents": 1000}, {"up_to": None, "unit_cents": 500}],
    )
    for day, q in ((1, 3), (9, 12), (20, 7)):
        add_event(db, user, seats, q, oct_day(day))
    run(db, fake)
    (invoice,) = invoices_of(db, user)
    (line,) = lines_of(db, invoice.id)
    assert (line.quantity, line.amount_cents) == (12, 5 * 1000 + 7 * 500)


def test_count_aggregation_ignores_quantities(db: Session, fake: FakeProvider, user: int) -> None:
    add_card(db, user)
    builds = make_meter(
        db, key="builds", name="Builds", unit="build", aggregation="count", tiers=[{"up_to": None, "unit_cents": 25}]
    )
    for q in (0, 100, 5):
        add_event(db, user, builds, q, oct_day(5))
    run(db, fake)
    (line,) = lines_of(db, invoices_of(db, user)[0].id)
    assert (line.quantity, line.amount_cents) == (3, 75)


def test_zero_usage_is_paid_with_no_charge(db: Session, fake: FakeProvider, user: int, api_meter: int) -> None:
    add_card(db, user)
    add_event(db, user, api_meter, 0, oct_day(2))
    add_event(db, user, api_meter, 999, oct_day(3))  # inside the free tier
    summary = run(db, fake)
    assert (summary.zero_amount, summary.invoices_created, summary.charged) == (1, 0, 0)
    (invoice,) = invoices_of(db, user)
    assert (invoice.status, invoice.subtotal_cents, invoice.order_id) == ("paid", 0, None)
    (line,) = lines_of(db, invoice.id)
    assert (line.quantity, line.amount_cents) == (999, 0)
    assert fake.count("charge") == 0
    assert run(db, fake).zero_amount == 0  # and a rerun leaves it alone


def test_customers_without_usage_get_no_invoice(db: Session, fake: FakeProvider, user: int, api_meter: int) -> None:
    run(db, fake)
    assert invoices_of(db, user) == []


def test_total_below_the_card_minimum_rolls_into_next_period(db: Session, fake: FakeProvider, user: int) -> None:
    add_card(db, user)
    meter = make_meter(db, key="tiny", tiers=FLAT_10C)
    add_event(db, user, meter, 3, oct_day(10))  # 30 cents: can't be charged on its own
    summary = run(db, fake)
    assert summary.carried_forward == 1
    assert invoices_of(db, user) == []

    add_event(db, user, meter, 4, datetime(2026, 11, 10, tzinfo=UTC))
    run(db, fake, NOV, AFTER_NOV)
    (invoice,) = invoices_of(db, user)
    assert invoice.period_start == NOV.start
    (line,) = lines_of(db, invoice.id)
    assert (line.quantity, line.amount_cents) == (7, 70)
    assert invoice.status == "paid"


# ---------------------------------------------------------------- late events


def test_late_events_are_billed_in_the_next_run(db: Session, fake: FakeProvider, user: int, api_meter: int) -> None:
    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    run(db, fake)
    (october,) = invoices_of(db, user)

    late = add_event(db, user, api_meter, 3000, oct_day(31, 23))  # arrives after October was billed
    rerun = run(db, fake, now=AFTER_OCT + timedelta(days=2))
    assert (rerun.customers, rerun.invoices_existing, rerun.invoices_created) == (1, 1, 0)
    assert lines_of(db, october.id)[0].quantity == 5000  # the closed invoice is untouched
    assert db.execute(text("SELECT invoice_id FROM usage_events WHERE id = :e"), {"e": late}).scalar() is None

    add_event(db, user, api_meter, 500, datetime(2026, 11, 5, tzinfo=UTC))
    run(db, fake, NOV, AFTER_NOV)
    october_again, november = invoices_of(db, user)
    assert october_again.id == october.id
    (line,) = lines_of(db, november.id)
    assert line.quantity == 3500  # November's 500 plus October's late 3000
    # Each month priced with its own tiers: October's free 1000 went on October's invoice, so
    # the late 3000 cost 2c each; November's 500 are inside November's free tier. One month's
    # tiers over 3500 calls would give 5000c.
    assert line.amount_cents == 3000 * 2
    assert [(m["period"], m["already_billed"], m["quantity"], m["amount_cents"]) for m in line.tier_detail] == [
        ("2026-10", 5000, 3000, 6000),
        ("2026-11", 0, 500, 0),
    ]
    assert db.execute(text("SELECT invoice_id FROM usage_events WHERE id = :e"), {"e": late}).scalar() == november.id


def test_period_must_be_over(db: Session, fake: FakeProvider) -> None:
    with pytest.raises(AppError) as exc:
        run(db, fake, NOV, now=datetime(2026, 11, 30, 23, 59, tzinfo=UTC))
    assert (exc.value.code, exc.value.status) == ("period_not_over", 422)
    assert run(db, fake, NOV, now=NOV.end).customers == 0  # from the first instant after it


# ---------------------------------------------------------------- failed payments


def test_no_saved_card_leaves_the_invoice_open_and_emails(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    add_event(db, user, api_meter, 5000, oct_day(10))
    summary = run(db, fake)
    assert summary.payment_failed == 1
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "open"
    assert order_of(db, invoice.order_id).status == "failed"
    assert fake.count("charge") == 0
    (email,) = emails(db, "invoice_payment_failed")
    assert email.payload["to"] == "metered@example.com"
    assert email.payload["context"]["reason_code"] == "no_payment_method"
    assert email.payload["context"]["total"] == "$80.00"

    # The customer adds a card; the next run charges the invoice.
    add_card(db, user)
    again = run(db, fake)
    assert again.charged == 1
    assert invoices_of(db, user)[0].status == "paid"
    assert order_of(db, invoice.order_id).status == "paid"
    assert len(emails(db, "invoice_payment_failed")) == 1


def test_declined_card_leaves_the_invoice_open_and_is_not_recharged(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    add_card(db, user, "pm_card_declined")
    add_event(db, user, api_meter, 5000, oct_day(10))
    summary = run(db, fake)
    assert summary.payment_failed == 1
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "open"
    (payment,) = payments_of(db, invoice.order_id)
    assert (payment.status, payment.failure_code) == ("failed", "card_declined")
    assert order_of(db, invoice.order_id).status == "failed"
    (email,) = emails(db, "invoice_payment_failed")
    assert email.payload["context"]["reason_code"] == "card_declined"

    again = run(db, fake)
    assert (again.charged, again.payment_failed) == (0, 0)
    assert fake.count("charge") == 1


def test_detached_default_card_is_not_used(db: Session, fake: FakeProvider, user: int, api_meter: int) -> None:
    pm = add_card(db, user)
    db.execute(text("UPDATE payment_methods SET detached_at = now() WHERE id = :p"), {"p": pm})
    add_event(db, user, api_meter, 5000, oct_day(10))
    assert run(db, fake).payment_failed == 1
    assert fake.count("charge") == 0


def test_invoice_paid_later_through_the_order(db: Session, fake: FakeProvider, user: int, api_meter: int) -> None:
    """3-D Secure: the off-session charge needs the customer, the invoice stays open; when the
    order is paid later (the provider's webhook calls mark_order_paid) the invoice is paid."""
    add_card(db, user, "pm_card_authentication_required")
    add_event(db, user, api_meter, 5000, oct_day(10))
    assert run(db, fake).payment_failed == 1
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "open"
    order = invoicing.orders_repo.lock(db, invoice.order_id)
    assert order is not None
    fulfilment.mark_order_paid(db, order, now=AFTER_OCT, payment_id=None)
    assert invoices_of(db, user)[0].status == "paid"


def test_provider_customer_is_created_once(db: Session, fake: FakeProvider, user: int, api_meter: int) -> None:
    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    run(db, fake)
    customer = db.execute(text("SELECT stripe_customer_id FROM users WHERE id = :u"), {"u": user}).scalar()
    assert customer is not None and customer.startswith("cus_")
    assert fake.count("customer") == 1


# ---------------------------------------------------------------- scheduling


def test_scheduler_enqueues_the_previous_month_once(db: Session) -> None:
    now = datetime(2026, 12, 1, 0, 30, tzinfo=UTC)
    assert invoicing.schedule_previous_month(db, now=now) is not None
    assert invoicing.schedule_previous_month(db, now=now + timedelta(hours=1)) is None
    (job,) = jobs_of(db, "invoice_run")
    assert (job.payload, job.dedupe_key) == ({"period": "2026-11"}, "invoice-run:2026-11")


def test_scheduler_across_the_year_boundary(db: Session) -> None:
    invoicing.schedule_previous_month(db, now=datetime(2027, 1, 1, 0, 5, tzinfo=UTC))
    assert jobs_of(db, "invoice_run")[0].payload == {"period": "2026-12"}


def test_invoice_run_job(db: Session, user: int, api_meter: int) -> None:
    """The job handler uses the app's provider (a FakeProvider in tests)."""
    from app.clock import FrozenClock
    from app.payments import get_provider

    clock = FrozenClock(datetime.now(UTC))  # jobs become claimable at the database's now()
    previous = period_containing(clock.now()).previous()
    add_card(db, user)
    add_event(db, user, api_meter, 5000, previous.start + timedelta(days=1))
    invoicing.schedule_previous_month(db, now=clock.now())
    before = get_provider().count("charge")  # type: ignore[attr-defined]
    assert run_jobs(db, kinds={"invoice_run"}, clock=clock) == 1
    assert invoices_of(db, user)[0].status == "paid"
    assert get_provider().count("charge") == before + 1  # type: ignore[attr-defined]


def test_order_paid_subscriber_ignores_other_orders(db: Session, user: int) -> None:
    order_id = db.execute(
        text(
            "INSERT INTO orders (user_id, kind, subtotal_cents, total_cents) VALUES (:u, 'checkout', 0, 0) RETURNING id"
        ),
        {"u": user},
    ).scalar_one()
    assert invoicing.on_order_paid(db, order_id) is False


def test_invoice_run_job_raises_on_provider_errors_so_the_queue_retries(
    db: Session, user: int, api_meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.clock import FrozenClock
    from app.handlers import usage as handlers
    from app.jobs.registry import get_handler, periodic_jobs

    assert get_handler("invoice_run") is handlers.invoice_run
    assert any(p.kind == "invoice_scheduler" and p.every_seconds == 3600 for p in periodic_jobs())

    fake = make_fake()
    fake.fail_next = ProviderError("api_connection_error", "Network down")
    monkeypatch.setattr(handlers, "get_provider", lambda: fake)
    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    with pytest.raises(RuntimeError, match="failed; retrying"):
        handlers.invoice_run(db, {"period": "2026-10"}, FrozenClock(AFTER_OCT))
    assert invoices_of(db, user)[0].status == "open"  # built and committed; the retry charges it
    handlers.invoice_run(db, {"period": "2026-10"}, FrozenClock(AFTER_OCT))
    assert invoices_of(db, user)[0].status == "paid"


# ---------------------------------------------------------------- months priced separately


def nov_day(day: int) -> datetime:
    return datetime(2026, 11, day, 12, tzinfo=UTC)


def test_carried_forward_usage_gets_its_own_months_free_tier(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    """October: 1010 calls = 20c, below the card minimum, carried forward. November: 1030
    calls = 60c. Each month has its own 1000 free calls: 20c + 60c = 80c, not 2040 calls
    priced as one month (2080c)."""
    add_card(db, user)
    add_event(db, user, api_meter, 1010, oct_day(15))
    assert run(db, fake).carried_forward == 1

    add_event(db, user, api_meter, 1030, nov_day(15))
    run(db, fake, NOV, AFTER_NOV)
    (invoice,) = invoices_of(db, user)
    (line,) = lines_of(db, invoice.id)
    assert (line.quantity, line.amount_cents) == (2040, 80)
    assert [(m["period"], m["quantity"], m["amount_cents"]) for m in line.tier_detail] == [
        ("2026-10", 1010, 20),
        ("2026-11", 1030, 60),
    ]
    assert (invoice.subtotal_cents, invoice.status) == (80, "paid")
    assert items_of(db, invoice.order_id)[0].unit_amount_cents == 80


def test_late_events_straddling_a_tier_boundary_continue_where_the_month_left_off(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    add_card(db, user)
    add_event(db, user, api_meter, 9500, oct_day(3))  # October: 8500 x 2c = 17000c
    run(db, fake)
    add_event(db, user, api_meter, 1000, oct_day(31, 22))  # late: 500 at 2c, then 500 at 1c
    run(db, fake, NOV, AFTER_NOV)
    november = invoices_of(db, user)[1]
    (line,) = lines_of(db, november.id)
    assert line.amount_cents == 500 * 2 + 500 * 1
    (october_part,) = line.tier_detail
    assert [t["units"] for t in october_part["tiers"]] == [0, 500, 500]


def test_late_max_report_is_compared_with_its_own_months_peak(db: Session, fake: FakeProvider, user: int) -> None:
    add_card(db, user)
    seats = make_meter(
        db,
        key="seats.late",
        name="Seats",
        unit="seat",
        aggregation="max",
        tiers=[{"up_to": 5, "unit_cents": 1000}, {"up_to": None, "unit_cents": 500}],
    )
    add_event(db, user, seats, 12, oct_day(9))  # October billed for 12 seats
    run(db, fake)
    add_event(db, user, seats, 8, oct_day(30))  # late, below October's billed peak: free
    add_event(db, user, seats, 14, oct_day(31))  # late, above it: 2 more seats at 500c
    add_event(db, user, seats, 3, nov_day(10))  # November's own peak: 3 x 1000c
    run(db, fake, NOV, AFTER_NOV)
    (line,) = lines_of(db, invoices_of(db, user)[1].id)
    assert line.amount_cents == 2 * 500 + 3 * 1000
    assert [(m["period"], m["already_billed"], m["quantity"]) for m in line.tier_detail] == [
        ("2026-10", 12, 2),
        ("2026-11", 0, 3),
    ]


def test_estimate_prices_late_events_like_the_next_invoice(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    from app.services import usage as usage_service

    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    run(db, fake)
    add_event(db, user, api_meter, 3000, oct_day(31, 23))  # late
    add_event(db, user, api_meter, 500, nov_day(5))
    est = usage_service.current_usage(db, user, now=nov_day(20))
    (m,) = [m for m in est.meters if m.meter.id == api_meter]
    assert (m.charge.quantity, m.charge.amount_cents) == (3500, 6000)

    run(db, fake, NOV, AFTER_NOV)
    (line,) = lines_of(db, invoices_of(db, user)[1].id)
    assert (line.quantity, line.amount_cents) == (m.charge.quantity, m.charge.amount_cents)


def test_invoice_build_reads_events_only_through_the_claim(
    db: Session, fake: FakeProvider, user: int, api_meter: int
) -> None:
    """usage_events has no index on invoice_id: building an invoice and showing it must not
    look events up by invoice_id (a full scan per customer). The claim (an UPDATE using the
    partial index on unbilled events) returns the aggregates itself."""
    from sqlalchemy import event

    add_card(db, user)
    add_event(db, user, api_meter, 5000, oct_day(10))
    add_event(db, user, api_meter, 50, oct_day(11))
    statements: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(" ".join(statement.split()))

    bind = db.connection()
    event.listen(bind, "before_cursor_execute", capture)
    try:
        invoicing.build_invoice(db, user, period=OCT, now=AFTER_OCT)
        detail = invoicing.invoice_detail(db, invoices_of(db, user)[0].id)
    finally:
        event.remove(bind, "before_cursor_execute", capture)
    touching = [s for s in statements if "usage_events" in s]
    assert len(touching) == 1 and touching[0].startswith("WITH claimed AS ( UPDATE usage_events")
    assert detail.events_count == 2
    assert [ln.events_count for ln in detail.lines] == [2]


# ---------------------------------------------------------------- one customer's failure


def bad_billing_address(db: Session, user_id: int) -> None:
    """An old snapshot that no longer validates as an Address."""
    db.execute(
        text(
            "INSERT INTO orders (user_id, kind, status, subtotal_cents, total_cents, billing_address)"
            " VALUES (:u, 'checkout', 'canceled', 0, 0, CAST(:a AS jsonb))"
        ),
        {"u": user_id, "a": json.dumps({"line1": 42, "country": None})},
    )


def test_one_customers_bad_data_does_not_stop_the_run(db: Session, fake: FakeProvider, api_meter: int) -> None:
    broken = make_user(db, email="broken@example.com")
    healthy = make_user(db, email="healthy@example.com")
    assert broken < healthy  # the run visits the broken customer first
    for uid, pm in ((broken, "pm_card_visa"), (healthy, "pm_card_mastercard")):
        add_card(db, uid, pm)
        add_event(db, uid, api_meter, 5000, oct_day(10))
    bad_billing_address(db, broken)

    summary = run(db, fake)

    assert (summary.customers, summary.errors, summary.invoices_created, summary.charged) == (2, 1, 1, 1)
    assert invoices_of(db, broken) == []  # rolled back: nothing billed or attached
    assert (
        db.execute(
            text("SELECT count(*) FROM usage_events WHERE user_id = :u AND invoice_id IS NULL"), {"u": broken}
        ).scalar_one()
        == 1
    )
    (invoice,) = invoices_of(db, healthy)
    assert invoice.status == "paid"
    assert fake.count("charge") == 1


def test_an_unexpected_error_recording_one_charge_does_not_stop_the_others(
    db: Session, fake: FakeProvider, api_meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = make_user(db, email="first@example.com")
    second = make_user(db, email="second@example.com")
    for uid, pm in ((first, "pm_card_visa"), (second, "pm_card_mastercard")):
        add_card(db, uid, pm)
        add_event(db, uid, api_meter, 5000, oct_day(10))

    real = invoicing.record_charge
    calls: list[int] = []

    def flaky(
        session: Session, provider: Any, invoice: Any, order: Any, result: Any, *, now: datetime, **kw: Any
    ) -> Any:
        calls.append(invoice.user_id)
        if invoice.user_id == first:
            raise RuntimeError("bug while recording")
        return real(session, provider, invoice, order, result, now=now, **kw)

    monkeypatch.setattr(invoicing, "record_charge", flaky)
    summary = run(db, fake)
    assert (summary.invoices_created, summary.errors, summary.charged) == (2, 1, 1)
    assert calls == [first, second]
    assert invoices_of(db, first)[0].status == "open"
    assert invoices_of(db, second)[0].status == "paid"

    monkeypatch.setattr(invoicing, "record_charge", real)
    again = run(db, fake)  # replays the first customer's charge with the same key, records it
    assert (again.charged, again.errors) == (1, 0)
    assert invoices_of(db, first)[0].status == "paid"
    assert fake.count("charge") == 2  # one per customer, never a second for the same order
