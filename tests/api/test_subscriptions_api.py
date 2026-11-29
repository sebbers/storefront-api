"""Account subscriptions API: list, cancel at period end, resume, switch card."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from tests.factories.subscriptions import (
    T0,
    add_card,
    api_overrides,
    jobs_of,
    login_at,
    make_discount,
    make_recurring,
    make_subscription,
    make_user,
    sub_events,
    sub_row,
)

NOW = T0 + timedelta(days=10)
FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(NOW)


@pytest.fixture
def api(client: TestClient, clock: FrozenClock) -> Iterator[TestClient]:
    with api_overrides(client, clock=clock):
        yield client


@pytest.fixture
def user(api: TestClient, db: Session, clock: FrozenClock) -> int:
    uid = make_user(db)
    login_at(api, db, uid, clock.now())
    return uid


def sub_for(db: Session, user: int, **kw: object) -> int:
    _, price = make_recurring(db, amount_cents=1200, name="Studio")
    return make_subscription(db, user, price, period_start=T0, anchor_day=31, **kw)  # type: ignore[arg-type]


# --- list ---------------------------------------------------------------------------------


def test_list_requires_login(client: TestClient) -> None:
    assert client.get("/api/v1/account/subscriptions").status_code == 401


def test_list_shows_live_then_past_with_next_charge(api: TestClient, db: Session, user: int) -> None:
    card = add_card(db, user)
    discount = make_discount(db, percent_off=25, duration="repeating", duration_periods=3)
    live = sub_for(db, user, quantity=2, payment_method_id=card, discount_id=discount, discount_periods_remaining=2)
    ended = sub_for(db, user, status="canceled")
    other = make_user(db)
    sub_for(db, other)

    res = api.get("/api/v1/account/subscriptions")
    assert res.status_code == 200, res.text
    body = res.json()
    assert [s["id"] for s in body] == [live, ended]
    first = body[0]
    assert first["status"] == "active" and first["product_name"] == "Studio"
    assert (first["quantity"], first["unit_amount_cents"], first["currency"]) == (2, 1200, "USD")
    assert (first["interval"], first["interval_count"]) == ("month", 1)
    assert first["current_period_end"] == FEB_28.isoformat().replace("+00:00", "Z")
    assert datetime.fromisoformat(first["next_charge_at"]) == FEB_28
    assert first["next_charge_amount_cents"] == 1800  # 2 x 12.00 - 25%
    assert first["has_discount"] is True and first["discount_periods_remaining"] == 2
    assert first["payment_method"] == {"brand": "visa", "last4": "4242"}
    assert first["payment_method_id"] == card and first["trial_ends_at"] is None
    assert body[1]["status"] == "canceled"
    assert body[1]["next_charge_at"] is None and body[1]["next_charge_amount_cents"] is None


def test_list_next_charge_for_past_due_is_the_retry_and_none_when_canceling(
    api: TestClient, db: Session, user: int
) -> None:
    retry_at = NOW + timedelta(days=1)
    sub_for(db, user, status="past_due", next_retry_at=retry_at)
    sub_for(db, user, cancel_at_period_end=True)
    discount = make_discount(db, percent_off=50, duration="repeating", duration_periods=1)
    sub_for(db, user, discount_id=discount, discount_periods_remaining=0)
    body = {
        s["status"] + str(s["cancel_at_period_end"]) + str(s["has_discount"]): s
        for s in api.get("/api/v1/account/subscriptions").json()
    }
    assert datetime.fromisoformat(body["past_dueFalseFalse"]["next_charge_at"]) == retry_at
    assert body["activeTrueFalse"]["next_charge_at"] is None
    assert body["activeFalseTrue"]["next_charge_amount_cents"] == 1200  # discount used up


def test_trialing_shows_trial_end(api: TestClient, db: Session, user: int) -> None:
    ends = T0 + timedelta(days=14)
    sub_for(db, user, status="trialing", period_end=ends)
    (s,) = api.get("/api/v1/account/subscriptions").json()
    assert datetime.fromisoformat(s["trial_ends_at"]) == ends == datetime.fromisoformat(s["next_charge_at"])


# --- cancel / resume ------------------------------------------------------------------------


def test_cancel_sets_cancel_at_period_end_and_is_idempotent(api: TestClient, db: Session, user: int) -> None:
    sid = sub_for(db, user)
    res = api.post(f"/api/v1/account/subscriptions/{sid}/cancel")
    assert res.status_code == 200, res.text
    assert res.json()["cancel_at_period_end"] is True and res.json()["status"] == "active"
    assert res.json()["next_charge_at"] is None
    row = sub_row(db, sid)
    assert row.cancel_at_period_end and row.canceled_at == NOW
    assert api.post(f"/api/v1/account/subscriptions/{sid}/cancel").status_code == 200
    reasons = [e.reason for e in sub_events(db, sid)]
    assert reasons.count("cancel_requested:customer") == 1
    audit = db.execute(
        text("SELECT actor_id FROM audit_log WHERE action = 'subscription.cancel_at_period_end' AND entity_id = :id"),
        {"id": sid},
    ).scalar_one()
    assert audit == user


def test_cancel_someone_elses_subscription_is_404(api: TestClient, db: Session, user: int) -> None:
    sid = sub_for(db, make_user(db))
    res = api.post(f"/api/v1/account/subscriptions/{sid}/cancel")
    assert res.status_code == 404 and res.json()["error"]["code"] == "subscription_not_found"
    assert api.post("/api/v1/account/subscriptions/999999999/cancel").status_code == 404


def test_cancel_an_ended_subscription_is_409(api: TestClient, db: Session, user: int) -> None:
    sid = sub_for(db, user, status="canceled")
    res = api.post(f"/api/v1/account/subscriptions/{sid}/cancel")
    assert res.status_code == 409 and res.json()["error"]["code"] == "subscription_not_active"


def test_resume_clears_the_pending_cancel(api: TestClient, db: Session, user: int) -> None:
    sid = sub_for(db, user)
    api.post(f"/api/v1/account/subscriptions/{sid}/cancel")
    res = api.post(f"/api/v1/account/subscriptions/{sid}/resume")
    assert res.status_code == 200, res.text
    assert res.json()["cancel_at_period_end"] is False
    assert datetime.fromisoformat(res.json()["next_charge_at"]) == FEB_28
    assert sub_row(db, sid).canceled_at is None
    assert sub_events(db, sid)[-1].reason == "resumed"
    assert api.post(f"/api/v1/account/subscriptions/{sid}/resume").status_code == 200  # idempotent


def test_resume_an_ended_subscription_is_409(api: TestClient, db: Session, user: int) -> None:
    sid = sub_for(db, user, status="canceled")
    res = api.post(f"/api/v1/account/subscriptions/{sid}/resume")
    assert res.status_code == 409 and res.json()["error"]["code"] == "subscription_ended"


def test_resume_after_the_period_ended_is_409(api: TestClient, db: Session, user: int, clock: FrozenClock) -> None:
    sid = sub_for(db, user, cancel_at_period_end=True)
    clock.advance(days=30)  # past Feb 28; the renewal job hasn't run yet
    login_at(api, db, user, clock.now())
    res = api.post(f"/api/v1/account/subscriptions/{sid}/resume")
    assert res.status_code == 409 and res.json()["error"]["code"] == "subscription_period_ended"


# --- switch card ----------------------------------------------------------------------------


def test_switch_card(api: TestClient, db: Session, user: int) -> None:
    old = add_card(db, user)
    new = add_card(db, user, "pm_card_mastercard", default=False)
    sid = sub_for(db, user, payment_method_id=old)
    res = api.put(f"/api/v1/account/subscriptions/{sid}/payment-method", json={"payment_method_id": new})
    assert res.status_code == 200, res.text
    assert res.json()["payment_method_id"] == new
    assert sub_row(db, sid).payment_method_id == new
    assert jobs_of(db, "renew_subscription") == []  # active: nothing to retry
    assert (
        db.execute(
            text("SELECT count(*) FROM audit_log WHERE action = 'subscription.payment_method_changed'")
        ).scalar_one()
        == 1
    )


def test_switch_card_while_past_due_enqueues_an_immediate_retry(api: TestClient, db: Session, user: int) -> None:
    card = add_card(db, user, "pm_card_mastercard")
    sid = sub_for(db, user, status="past_due", retry_count=1, next_retry_at=NOW + timedelta(days=2))
    res = api.put(f"/api/v1/account/subscriptions/{sid}/payment-method", json={"payment_method_id": card})
    assert res.status_code == 200, res.text
    (job,) = jobs_of(db, "renew_subscription")
    assert job.payload == {"subscription_id": sid, "retry_count": 1}
    end = sub_row(db, sid).current_period_end.astimezone(UTC).isoformat()
    assert job.run_at == NOW and job.dedupe_key == f"card_retry:{sid}:{end}:1:{card}"


def test_switch_to_someone_elses_card_is_404(api: TestClient, db: Session, user: int) -> None:
    theirs = add_card(db, make_user(db))
    sid = sub_for(db, user)
    res = api.put(f"/api/v1/account/subscriptions/{sid}/payment-method", json={"payment_method_id": theirs})
    assert res.status_code == 404 and res.json()["error"]["code"] == "payment_method_not_found"


def test_switch_card_on_an_ended_subscription_is_409(api: TestClient, db: Session, user: int) -> None:
    card = add_card(db, user)
    sid = sub_for(db, user, status="canceled")
    res = api.put(f"/api/v1/account/subscriptions/{sid}/payment-method", json={"payment_method_id": card})
    assert res.status_code == 409


def test_switch_card_validates_the_body(api: TestClient, db: Session, user: int) -> None:
    sid = sub_for(db, user)
    res = api.put(f"/api/v1/account/subscriptions/{sid}/payment-method", json={})
    assert res.status_code == 422 and res.json()["error"]["field"] == "payment_method_id"


def test_openapi_operation_ids(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    ops = {m["operationId"] for p, item in paths.items() if "/account/subscriptions" in p for m in item.values()}
    assert ops == {
        "listAccountSubscriptions",
        "cancelAccountSubscription",
        "resumeAccountSubscription",
        "updateSubscriptionPaymentMethod",
    }
