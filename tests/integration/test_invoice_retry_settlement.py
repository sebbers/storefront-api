"""Usage invoice retries that must not be lost: a retry that finds the invoice busy (a pay
request holds its charge lock) is rerun by the queue; a charge that came back `processing` and
was later failed by its webhook (or found failed by a lookup) gets the failure bookkeeping of
a synchronous decline, so the schedule starts or moves on. Also attempts never recorded past
the idempotency window (looked up by metadata), replays the provider refuses, and Stripe's
off-session 3D Secure decline shape."""

from datetime import UTC, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.db import get_engine
from app.domain.billing_periods import next_retry_at
from app.handlers import usage as usage_handlers
from app.payments.fake import FakeProvider
from app.payments.provider import ProviderError
from app.repositories import payments as payments_repo
from app.repositories import usage as usage_repo
from app.services import invoicing, webhooks
from tests.factories import make_user
from tests.factories.commerce import emails, jobs_of, make_fake
from tests.factories.subscriptions import processing_provider
from tests.factories.usage import STANDARD_TIERS, add_card, add_event, invoices_of, make_meter, payments_of
from tests.integration.test_invoice_recovery import AFTER_OCT, DAY, OCT, billed, deliver, retry


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db, email="metered@example.com", name="Meg Metered")


@pytest.fixture
def meter(db: Session) -> int:
    return make_meter(db, key="api.calls", name="API calls", unit="call", tiers=STANDARD_TIERS, product_name="Acme API")


def switch_card(db: Session, user: int, pm: str) -> None:
    db.execute(text("UPDATE payment_methods SET is_default = false WHERE user_id = :u"), {"u": user})
    add_card(db, user, pm)
    db.commit()


def attempts(db: Session, order_id: int) -> list[Any]:
    return list(
        db.execute(text("SELECT * FROM charge_attempts WHERE order_id = :o ORDER BY id"), {"o": order_id}).all()
    )


def failed_event(payment: Any, code: str = "insufficient_funds") -> dict[str, Any]:
    return {
        "id": payment.provider_payment_id,
        "amount": payment.amount_cents,
        "currency": "usd",
        "status": "requires_payment_method",
        "last_payment_error": {"code": code, "message": "The debit was returned"},
    }


def test_a_retry_that_finds_the_invoice_busy_is_rerun_by_the_queue_not_lost(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    monkeypatch.setattr(usage_handlers, "get_provider", lambda: fake)
    payload = {"invoice_id": invoice.id, "retry_count": 0}
    with get_engine().connect() as other:  # a pay request is charging it right now
        assert usage_repo.try_charge_lock(other, invoice.id)
        assert invoicing.charge_invoice(db, fake, invoice.id, now=AFTER_OCT + DAY, mode="retry", retry_count=0) == (
            "busy"
        )
        with pytest.raises(RuntimeError, match="another runner"):
            usage_handlers.invoice_retry(db, payload, FrozenClock(AFTER_OCT + DAY))
        usage_repo.release_charge_lock(other, invoice.id)
    usage_handlers.invoice_retry(db, payload, FrozenClock(AFTER_OCT + DAY))  # the queue's rerun
    assert invoices_of(db, user)[0].retry_count == 1


def test_the_retry_dedupe_key_names_the_due_time(db: Session, fake: FakeProvider, user: int, meter: int) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    due = invoices_of(db, user)[0].next_retry_at.astimezone(UTC)
    assert invoicing.schedule_retries(db, now=AFTER_OCT + DAY) == 1
    (job,) = jobs_of(db, "invoice_retry")
    assert job.dedupe_key == invoicing.retry_dedupe_key(invoice.id, 0, due)
    assert due.isoformat() in job.dedupe_key


def test_a_first_charge_that_was_processing_and_then_failed_starts_the_schedule(
    db: Session, user: int, meter: int
) -> None:
    fake = processing_provider()
    add_card(db, user, "pm_card_processing")
    invoice = billed(db, fake, user, meter)
    (payment,) = payments_of(db, invoice.order_id)
    assert payment.status == "processing"
    assert invoices_of(db, user)[0].first_failed_at is None and emails(db, "invoice_payment_failed") == []

    failed_at = AFTER_OCT + DAY / 2
    deliver(db, "payment_intent.payment_failed", failed_event(payment), failed_at)
    row = invoices_of(db, user)[0]
    assert (row.status, row.retry_count, row.first_failed_at) == ("open", 0, failed_at)
    assert row.next_retry_at == next_retry_at(failed_at.astimezone(UTC), 0)
    (mail,) = emails(db, "invoice_payment_failed")
    assert mail.payload["context"]["reason_code"] == "insufficient_funds"
    assert invoicing.schedule_retries(db, now=row.next_retry_at) == 1


def test_a_retry_that_was_processing_and_then_failed_moves_the_schedule_on(
    db: Session, fake: FakeProvider, user: int, meter: int
) -> None:
    add_card(db, user, "pm_card_declined")
    invoice = billed(db, fake, user, meter)
    first = invoices_of(db, user)[0].first_failed_at.astimezone(UTC)
    switch_card(db, user, "pm_card_processing")
    slow = processing_provider()
    assert retry(db, slow, invoice.id, AFTER_OCT + DAY) == "processing"
    assert invoices_of(db, user)[0].retry_count == 0  # unchanged while it settles

    payment = payments_of(db, invoice.order_id)[-1]
    deliver(db, "payment_intent.payment_failed", failed_event(payment), AFTER_OCT + DAY + timedelta(hours=6))
    row = invoices_of(db, user)[0]
    assert (row.retry_count, row.next_retry_at) == (1, next_retry_at(first, 1))
    assert [m.dedupe_key for m in emails(db, "invoice_payment_failed")][
        -1
    ] == f"email:invoice_payment_failed:{invoice.id}:retry:1"
    # Another failure event for the same intent changes nothing more.
    stored = payments_repo.insert_event(
        db,
        provider="stripe",
        event_id="evt_second_failure",
        type="payment_intent.payment_failed",
        payload={"id": "evt_second_failure", "created": 2_000_000_000, "data": {"object": failed_event(payment)}},
    )
    assert stored is not None
    webhooks.process(db, stored, payment_provider="fake", now=AFTER_OCT + 2 * DAY)
    db.commit()
    assert invoices_of(db, user)[0].retry_count == 1


def test_a_failed_debit_found_by_lookup_is_recorded_and_a_pay_request_then_charges(
    db: Session, user: int, meter: int
) -> None:
    """The debit failed at the provider but its webhook was lost. The customer's pay request
    looks it up, records that failure (the schedule starts), and charges their new card."""
    slow = processing_provider()
    add_card(db, user, "pm_card_processing")
    invoice = billed(db, slow, user, meter)
    (payment,) = payments_of(db, invoice.order_id)
    slow.set_intent_status(payment.provider_payment_id, "requires_payment_method")
    switch_card(db, user, "pm_card_visa")
    now = AFTER_OCT + 2 * DAY
    assert invoicing.charge_invoice(db, slow, invoice.id, now=now, mode="pay", request_key="pay-1") == "charged"
    statuses = [p.status for p in payments_of(db, invoice.order_id)]
    assert statuses[0] in ("failed", "canceled") and statuses[-1] == "succeeded"
    assert invoices_of(db, user)[0].status == "paid"


def test_stripe_payment_failed_webhook_for_an_off_session_3ds_invoice_keeps_the_action(
    db: Session, fake: FakeProvider, user: int, meter: int
) -> None:
    add_card(db, user, "pm_card_authentication_required")
    invoice = billed(db, fake, user, meter)
    (payment,) = payments_of(db, invoice.order_id)
    assert fake.get_payment_intent(payment.provider_payment_id).status == "requires_payment_method"
    obj = {
        **failed_event(payment, code="authentication_required"),
        "client_secret": payment.client_secret,
        "metadata": {"order_id": str(invoice.order_id)},
    }
    deliver(db, "payment_intent.payment_failed", obj, AFTER_OCT + timedelta(seconds=10))
    (after,) = payments_of(db, invoice.order_id)
    assert after.status == "requires_action"
    (row,) = invoicing.account_invoices(db, user, after_id=None, limit=10)[0]
    assert row.action is not None and row.action.client_secret == payment.client_secret
    assert len(emails(db, "invoice_payment_failed")) == 1  # the charge's own email, no second one


def crash_in(monkeypatch: pytest.MonkeyPatch, target: Any, name: str) -> None:
    def crash(*args: Any, **kwargs: Any) -> Any:
        raise SystemExit("worker killed")

    monkeypatch.setattr(target, name, crash)


LATER = AFTER_OCT + invoicing.REPLAY_WINDOW + timedelta(minutes=1)


def test_an_old_unrecorded_attempt_that_charged_is_found_by_metadata_and_recorded(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_visa")
    add_event(db, user, meter, 5000, OCT.start)
    with monkeypatch.context() as m:
        crash_in(m, invoicing, "record_charge")
        with pytest.raises(SystemExit):
            invoicing.run(db, fake, period=OCT, now=AFTER_OCT)
    db.rollback()
    invoicing.run(db, fake, period=OCT, now=LATER)
    assert invoices_of(db, user)[0].status == "paid"
    assert fake.count("charge") == 1
    assert len([c for c in fake.calls if c[0] == "charge_off_session"]) == 1  # not replayed
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'payment.needs_review'")).scalar_one() == 0


def test_an_old_unrecorded_attempt_that_never_reached_the_provider_is_abandoned_and_charged_afresh(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_visa")
    add_event(db, user, meter, 5000, OCT.start)
    with monkeypatch.context() as m:
        crash_in(m, fake, "charge_off_session")
        with pytest.raises(SystemExit):
            invoicing.run(db, fake, period=OCT, now=AFTER_OCT)
    db.rollback()
    invoicing.run(db, fake, period=OCT, now=LATER)
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "paid"
    first, second = attempts(db, invoice.order_id)
    assert first.abandoned_at is not None and second.provider_payment_id is not None
    reason = db.execute(
        text("SELECT after->>'reason' FROM audit_log WHERE action = 'charge_attempt.abandoned'")
    ).scalar_one()
    assert reason == "no_intent_at_provider"


def test_a_replay_the_provider_refuses_is_abandoned_and_the_new_default_card_charged(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_visa")
    add_event(db, user, meter, 5000, OCT.start)
    with monkeypatch.context() as m:
        crash_in(m, fake, "charge_off_session")
        with pytest.raises(SystemExit):
            invoicing.run(db, fake, period=OCT, now=AFTER_OCT)
    db.rollback()
    switch_card(db, user, "pm_card_mastercard")
    real = fake.charge_off_session

    def charge(**kwargs: Any) -> Any:
        if kwargs["payment_method_id"] == "pm_card_visa":  # detached since
            raise ProviderError("resource_missing", "No such PaymentMethod", kind="invalid_request")
        return real(**kwargs)

    monkeypatch.setattr(fake, "charge_off_session", charge)
    invoicing.run(db, fake, period=OCT, now=AFTER_OCT + timedelta(minutes=5))
    (invoice,) = invoices_of(db, user)
    assert invoice.status == "paid"
    first, second = attempts(db, invoice.order_id)
    assert (first.provider_payment_method_id, first.abandoned_at is not None) == ("pm_card_visa", True)
    assert second.provider_payment_method_id == "pm_card_mastercard"


def test_a_fresh_attempt_the_provider_refuses_is_a_failed_charge_with_a_schedule(
    db: Session, fake: FakeProvider, user: int, meter: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_card(db, user, "pm_card_visa")

    def refuse(**kwargs: Any) -> Any:
        raise ProviderError("parameter_invalid", "Bad request", kind="invalid_request")

    monkeypatch.setattr(fake, "charge_off_session", refuse)
    invoice = billed(db, fake, user, meter)
    row = invoices_of(db, user)[0]
    assert (row.status, row.first_failed_at) == ("open", AFTER_OCT)
    (mail,) = emails(db, "invoice_payment_failed")
    assert mail.payload["context"]["reason_code"] == "parameter_invalid"
    (attempt,) = attempts(db, invoice.order_id)
    assert attempt.abandoned_at is not None
