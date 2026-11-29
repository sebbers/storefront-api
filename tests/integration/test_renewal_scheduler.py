"""The renewal_scheduler periodic job: due renewals, due retries, trial-ending notices, all
deduped; and the renew_subscription job handler end to end."""

from datetime import UTC, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.jobs.registry import get_handler, periodic_jobs
from app.services import subscriptions as service
from tests.factories.subscriptions import (
    T0,
    add_card,
    emails,
    fake_provider,
    jobs_of,
    make_recurring,
    make_subscription,
    make_user,
    run_jobs,
    sub_row,
    tick,
    use_provider,
)

FEB_28 = T0.replace(month=2, day=28)


def test_scheduler_is_registered_every_five_minutes() -> None:
    assert any(p.kind == "renewal_scheduler" and p.every_seconds == 300 for p in periodic_jobs())
    assert get_handler("renewal_scheduler") is not None and get_handler("renew_subscription") is not None


def test_due_renewals_are_enqueued_once_with_the_period_in_the_dedupe_key(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db)
    due = make_subscription(db, user, price, period_start=T0)
    _, price2 = make_recurring(db)
    trialing = make_subscription(db, user, price2, status="trialing", period_start=T0, period_end=FEB_28)
    _, price3 = make_recurring(db)
    make_subscription(db, user, price3, period_start=T0 + timedelta(days=5))  # not due yet
    _, price4 = make_recurring(db)
    make_subscription(db, user, price4, status="canceled", period_start=T0)

    now = FEB_28 + timedelta(minutes=1)
    first = service.schedule(db, now=now)
    second = service.schedule(db, now=now + timedelta(minutes=5))
    assert (first.renewals, second.renewals) == (2, 0)
    jobs = jobs_of(db, "renew_subscription")
    end = FEB_28.isoformat()
    assert sorted(j.dedupe_key for j in jobs) == sorted([f"renew:{due}:{end}", f"renew:{trialing}:{end}"])
    assert {j.payload["subscription_id"] for j in jobs} == {due, trialing}
    assert all(j.payload["period_end"] == end for j in jobs)


def test_due_retries_are_enqueued_once_per_retry_count(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db)
    sid = make_subscription(db, user, price, status="past_due", retry_count=1, next_retry_at=FEB_28)
    _, price2 = make_recurring(db)
    make_subscription(db, user, price2, status="past_due", next_retry_at=FEB_28 + timedelta(days=1))

    assert service.schedule(db, now=FEB_28).retries == 1
    assert service.schedule(db, now=FEB_28 + timedelta(minutes=5)).retries == 0
    (job,) = jobs_of(db, "renew_subscription")
    end = sub_row(db, sid).current_period_end
    assert job.dedupe_key == f"retry:{sid}:{end.astimezone(UTC).isoformat()}:1"
    assert job.payload == {"subscription_id": sid, "retry_count": 1}


def test_trial_ending_email_three_days_before_once(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=1200, trial_days=14, name="Studio")
    ends = T0 + timedelta(days=14)
    sid = make_subscription(db, user, price, status="trialing", period_start=T0, period_end=ends)
    _, price2 = make_recurring(db, trial_days=14)
    make_subscription(db, user, price2, status="trialing", period_start=T0, period_end=ends, cancel_at_period_end=True)

    assert service.schedule(db, now=ends - timedelta(days=4)).trial_notices == 0
    assert service.schedule(db, now=ends - timedelta(days=3)).trial_notices == 1
    assert service.schedule(db, now=ends - timedelta(days=2)).trial_notices == 0
    (mail,) = emails(db, "trial_ending")
    ctx = mail.payload["context"]
    assert (ctx["product_name"], ctx["amount_cents"], ctx["trial_ends_at"]) == ("Studio", 1200, ends.isoformat())
    assert mail.dedupe_key == f"email:trial_ending:{sid}:{ends.isoformat()}"


def test_scheduler_and_job_handlers_renew_end_to_end(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = fake_provider()
    use_provider(monkeypatch, fake)
    user = make_user(db)
    card = add_card(db, user)
    _, price = make_recurring(db)
    sid = make_subscription(db, user, price, period_start=T0, payment_method_id=card)
    clock = FrozenClock(FEB_28 + timedelta(minutes=2))

    handler = get_handler("renewal_scheduler")
    assert handler is not None
    handler(db, {"bucket": 1}, clock)
    assert run_jobs(db, clock, kinds={"renew_subscription"}) == 1
    assert sub_row(db, sid).current_period_end > FEB_28
    assert fake.count("charge") == 1
    assert tick(db, clock) == 0  # nothing due any more


def test_retry_job_runs_through_the_handler(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = fake_provider()
    use_provider(monkeypatch, fake)
    user = make_user(db)
    card = add_card(db, user, "pm_card_declined")
    _, price = make_recurring(db)
    sid = make_subscription(db, user, price, period_start=T0, payment_method_id=card)
    clock = FrozenClock(FEB_28)
    tick(db, clock)
    assert sub_row(db, sid).status == "past_due"
    clock.advance(hours=23)
    assert tick(db, clock) == 0  # not yet
    clock.advance(hours=1)
    assert tick(db, clock) == 1
    assert sub_row(db, sid).retry_count == 1
    assert db.execute(text("SELECT count(*) FROM jobs WHERE kind = 'renew_subscription'")).scalar_one() == 2
