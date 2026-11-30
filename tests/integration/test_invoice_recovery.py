"""Usage invoice recovery: automatic retries (+1, +3, +5 days after the first failure) with an
email each time, then uncollectible; 3D Secure intents; crashes between charging and
recording; stale retry jobs."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.domain.tiers import Period
from app.payments.fake import FakeProvider
from app.repositories import payments as payments_repo
from app.services import invoicing, webhooks
from tests.factories import make_user
from tests.factories.commerce import emails, jobs_of, make_fake, run_jobs
from tests.factories.usage import STANDARD_TIERS, add_card, add_event, invoices_of, make_meter, payments_of

OCT = Period(2026, 10)
AFTER_OCT = datetime(2026, 11, 1, 1, 0, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db, email="metered@example.com", name="Meg Metered")


@pytest.fixture
def meter(db: Session) -> int:
    return make_meter(db, key="api.calls", name="API calls", unit="call", tiers=STANDARD_TIERS, product_name="Acme API")


def billed(db: Session, fake: FakeProvider, user: int, meter: int) -> Any:
    add_event(db, user, meter, 5000, datetime(2026, 10, 10, tzinfo=UTC))
    invoicing.run(db, fake, period=OCT, now=AFTER_OCT)
    (invoice,) = invoices_of(db, user)
    return invoice


def retry(db: Session, fake: FakeProvider, invoice_id: int, now: datetime) -> str:
    count = db.execute(text("SELECT retry_count FROM invoices WHERE id = :i"), {"i": invoice_id}).scalar_one()
    return invoicing.charge_invoice(db, fake, invoice_id, now=now, mode="retry", retry_count=count)


def deliver(db: Session, event_type: str, obj: dict[str, Any], now: datetime) -> None:
    event_id = f"evt_{obj['id']}_{event_type}"
    stored = payments_repo.insert_event(
        db,
        provider="stripe",
        event_id=event_id,
        type=event_type,
        payload={"id": event_id, "type": event_type, "created": int(now.timestamp()), "data": {"object": obj}},
    )
    assert stored is not None
    webhooks.process(db, stored, payment_provider="fake", now=now)
    db.commit()


def test_a_declined_invoice_starts_its_retry_schedule(db: Session, fake: FakeProvider, user: int, meter: int) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    assert (invoice.status, invoice.retry_count, invoice.first_failed_at) == ("open", 0, AFTER_OCT)
    assert invoice.next_retry_at == AFTER_OCT + DAY
    (mail,) = emails(db, "invoice_payment_failed")
    assert mail.payload["context"]["next_retry_at"] == (AFTER_OCT + DAY).isoformat()


def test_retries_at_1_3_5_days_with_an_email_each_then_uncollectible(
    db: Session, fake: FakeProvider, user: int, meter: int
) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    expected = [(1, AFTER_OCT + 3 * DAY), (2, AFTER_OCT + 5 * DAY)]
    for days, (count, next_at) in zip((1, 3), expected, strict=True):
        assert retry(db, fake, invoice.id, AFTER_OCT + days * DAY) == "payment_failed"
        row = invoices_of(db, user)[0]
        assert (row.status, row.retry_count, row.next_retry_at) == ("open", count, next_at)
    assert retry(db, fake, invoice.id, AFTER_OCT + 5 * DAY) == "payment_failed"
    row = invoices_of(db, user)[0]
    assert (row.status, row.retry_count, row.next_retry_at) == ("uncollectible", 3, None)
    assert fake.count("charge") == 4
    mails = emails(db, "invoice_payment_failed")
    assert len(mails) == 4  # the first charge and each of the three retries
    assert mails[-1].payload["context"]["final"] is True
    assert mails[-1].payload["context"]["next_retry_at"] is None
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'invoice.uncollectible'")).scalar_one() == 1
    # Nothing retries an uncollectible invoice on its own.
    assert invoicing.schedule_retries(db, now=AFTER_OCT + 30 * DAY) == 0


def test_the_scheduler_enqueues_each_retry_once_and_the_job_charges(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    assert invoicing.schedule_retries(db, now=AFTER_OCT + DAY / 2) == 0  # not due yet
    assert invoicing.schedule_retries(db, now=AFTER_OCT + DAY) == 1
    assert invoicing.schedule_retries(db, now=AFTER_OCT + DAY) == 0  # deduped
    (job,) = jobs_of(db, "invoice_retry")
    assert job.payload == {"invoice_id": invoice.id, "retry_count": 0}

    db.execute(text("UPDATE payment_methods SET is_default = false WHERE user_id = :u"), {"u": user})
    add_card(db, user, "pm_card_visa")  # the customer fixed their card
    monkeypatch.setattr("app.handlers.usage.get_provider", lambda: fake)
    assert run_jobs(db, kinds={"invoice_retry"}, clock=FrozenClock(AFTER_OCT + DAY)) == 1
    row = invoices_of(db, user)[0]
    assert (row.status, row.next_retry_at) == ("paid", None)


def test_a_retry_whose_job_went_dead_is_enqueued_again_and_recovers(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider was down for the retry job's whole attempt budget, so the job went dead
    without moving the schedule. Its dedupe key is taken for good; the scheduler enqueues a
    fresh run of the same retry instead of losing it, and only one while that run is live."""
    add_card(db, user, "pm_card_declined")
    billed(db, fake, user, meter)
    assert invoicing.schedule_retries(db, now=AFTER_OCT + DAY) == 1
    db.execute(text("UPDATE jobs SET status = 'dead', attempts = max_attempts WHERE kind = 'invoice_retry'"))
    db.commit()

    assert invoicing.schedule_retries(db, now=AFTER_OCT + DAY + timedelta(hours=1)) == 1
    assert invoicing.schedule_retries(db, now=AFTER_OCT + DAY + timedelta(hours=1)) == 0  # the rerun is live
    assert sorted(j.status for j in jobs_of(db, "invoice_retry")) == ["dead", "queued"]

    db.execute(text("UPDATE payment_methods SET is_default = false WHERE user_id = :u"), {"u": user})
    add_card(db, user, "pm_card_visa")
    monkeypatch.setattr("app.handlers.usage.get_provider", lambda: fake)
    assert run_jobs(db, kinds={"invoice_retry"}, clock=FrozenClock(AFTER_OCT + DAY + timedelta(hours=1))) == 1
    assert invoices_of(db, user)[0].status == "paid"
    assert invoicing.schedule_retries(db, now=AFTER_OCT + 2 * DAY) == 0


def test_a_stale_retry_job_charges_nothing(db: Session, fake: FakeProvider, user: int, meter: int) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    assert retry(db, fake, invoice.id, AFTER_OCT + DAY) == "payment_failed"
    assert (
        invoicing.charge_invoice(db, fake, invoice.id, now=AFTER_OCT + 3 * DAY, mode="retry", retry_count=0)
        == "skipped"
    )
    assert invoicing.charge_invoice(db, fake, invoice.id, now=AFTER_OCT + 2 * DAY, mode="retry", retry_count=1) == (
        "skipped"  # not due until day 3
    )
    assert fake.count("charge") == 2


def test_3ds_invoice_keeps_the_client_secret_and_the_webhook_pays_it(
    db: Session, fake: FakeProvider, user: int, meter: int
) -> None:
    add_card(db, user, "pm_card_authentication_required")
    invoice = billed(db, fake, user, meter)
    (payment,) = payments_of(db, invoice.order_id)
    assert payment.status == "requires_action" and payment.client_secret == f"{payment.provider_payment_id}_secret"
    (row,) = invoicing.account_invoices(db, user, after_id=None, limit=10)[0]
    assert row.action is not None and row.action.client_secret == payment.client_secret
    (mail,) = emails(db, "invoice_payment_failed")
    assert mail.payload["context"]["reason_code"] == "authentication_required"

    obj = {"id": payment.provider_payment_id, "amount": payment.amount_cents, "currency": "usd"}
    deliver(db, "payment_intent.succeeded", {**obj, "amount_received": payment.amount_cents}, AFTER_OCT + DAY / 4)
    assert invoices_of(db, user)[0].status == "paid"
    assert invoicing.account_invoices(db, user, after_id=None, limit=10)[0][0].action is None


def test_abandoned_3ds_intent_is_canceled_before_the_retry(
    db: Session, fake: FakeProvider, user: int, meter: int
) -> None:
    add_card(db, user, "pm_card_authentication_required")
    invoice = billed(db, fake, user, meter)
    (old,) = payments_of(db, invoice.order_id)
    assert retry(db, fake, invoice.id, AFTER_OCT + DAY) == "requires_action"
    assert fake.get_payment_intent(old.provider_payment_id).status == "canceled"
    assert [p.status for p in payments_of(db, invoice.order_id)] == ["canceled", "requires_action"]


def test_3ds_completed_before_the_retry_is_recorded_without_charging(
    db: Session, fake: FakeProvider, user: int, meter: int
) -> None:
    add_card(db, user, "pm_card_authentication_required")
    invoice = billed(db, fake, user, meter)
    (payment,) = payments_of(db, invoice.order_id)
    fake.set_intent_status(payment.provider_payment_id, "succeeded")
    assert retry(db, fake, invoice.id, AFTER_OCT + DAY) == "charged"
    assert fake.count("charge") == 1
    assert invoices_of(db, user)[0].status == "paid"


def test_crash_then_a_new_default_card_replays_the_original_request(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_visa")
    add_event(db, user, meter, 5000, datetime(2026, 10, 10, tzinfo=UTC))

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise SystemExit("worker killed")

    real = invoicing.record_charge
    monkeypatch.setattr(invoicing, "record_charge", crash)
    with pytest.raises(SystemExit):
        invoicing.run(db, fake, period=OCT, now=AFTER_OCT)
    db.rollback()
    monkeypatch.setattr(invoicing, "record_charge", real)
    db.execute(text("UPDATE payment_methods SET is_default = false WHERE user_id = :u"), {"u": user})
    add_card(db, user, "pm_card_mastercard")
    db.commit()

    invoicing.run(db, fake, period=OCT, now=AFTER_OCT + timedelta(minutes=5))
    assert invoices_of(db, user)[0].status == "paid"
    assert fake.count("charge") == 1
    assert [c[1]["pm"] for c in fake.calls if c[0] == "charge_off_session"] == ["pm_card_visa", "pm_card_visa"]


def test_an_uncollectible_invoice_paid_later_is_paid(db: Session, fake: FakeProvider, user: int, meter: int) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    for days in (1, 3, 5):
        retry(db, fake, invoice.id, AFTER_OCT + days * DAY)
    assert invoices_of(db, user)[0].status == "uncollectible"
    db.execute(text("UPDATE payment_methods SET is_default = false WHERE user_id = :u"), {"u": user})
    add_card(db, user, "pm_card_visa")
    db.commit()
    result = invoicing.pay_invoice(
        db, fake, user, invoice.id, idempotency_key="pay-after-uncollectible", now=AFTER_OCT + 9 * DAY
    )
    assert result.outcome == "charged"
    assert invoices_of(db, user)[0].status == "paid"


def kill_retry_jobs(db: Session) -> None:
    db.execute(text("UPDATE jobs SET status = 'dead', attempts = max_attempts WHERE kind = 'invoice_retry'"))
    db.commit()


def rerun_flags(db: Session, invoice_id: int) -> list[Any]:
    return list(
        db.execute(
            text(
                "SELECT after FROM audit_log WHERE action = 'invoice.needs_review'"
                " AND entity_type = 'invoice' AND entity_id = :i"
            ),
            {"i": invoice_id},
        ).scalars()
    )


def test_a_retry_that_keeps_dying_is_rerun_a_bounded_number_of_times_then_flagged(
    db: Session, fake: FakeProvider, user: int, meter: int
) -> None:
    """A handler bug (not an outage) kills every run: after MAX_RETRY_RERUNS reruns the retry
    is flagged for review once and the scheduler stops enqueueing it."""
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    now = AFTER_OCT + DAY
    assert invoicing.schedule_retries(db, now=now) == 1
    for _ in range(invoicing.MAX_RETRY_RERUNS):
        kill_retry_jobs(db)
        now += timedelta(hours=1)
        assert invoicing.schedule_retries(db, now=now) == 1
    kill_retry_jobs(db)
    for _ in range(5):
        now += timedelta(hours=1)
        assert invoicing.schedule_retries(db, now=now) == 0
    assert len(jobs_of(db, "invoice_retry")) == invoicing.MAX_RETRY_RERUNS + 1
    (flag,) = rerun_flags(db, invoice.id)
    assert flag["reason"] == "retry_reruns_exhausted"
    assert flag["retry_count"] == 0
    assert flag["last_dedupe_key"].endswith(f":rerun:{invoicing.MAX_RETRY_RERUNS}")


def test_a_flagged_retry_does_not_take_the_batch_from_other_due_retries(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_declined")
    stuck = billed(db, fake, user, meter)
    now = AFTER_OCT + DAY
    invoicing.schedule_retries(db, now=now)
    for _ in range(invoicing.MAX_RETRY_RERUNS + 1):
        kill_retry_jobs(db)
        now += timedelta(hours=1)
        invoicing.schedule_retries(db, now=now)
    assert len(rerun_flags(db, stuck.id)) == 1

    other = make_user(db, email="second@example.com", name="Sam Second")
    add_card(db, other, "pm_card_declined_second")  # card ids are unique; the fake matches by prefix
    add_event(db, other, meter, 5000, datetime(2026, 10, 12, tzinfo=UTC))
    invoicing.run(db, fake, period=OCT, now=AFTER_OCT)
    (second,) = invoices_of(db, other)
    assert (second.next_retry_at, second.id) > (stuck.next_retry_at, stuck.id)  # the stuck retry sorts first
    monkeypatch.setattr(invoicing, "RETRY_BATCH", 1)
    assert invoicing.schedule_retries(db, now=now + 2 * DAY) == 1
    (job,) = [j for j in jobs_of(db, "invoice_retry") if j.payload["invoice_id"] == second.id]
    assert job.status == "queued"
