"""GET /account/invoices and POST /account/invoices/{id}/pay."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.domain.tiers import Period
from app.payments.fake import FakeProvider
from app.services import invoicing
from tests.factories import make_user
from tests.factories.commerce import make_fake
from tests.factories.subscriptions import api_overrides, login_at
from tests.factories.usage import STANDARD_TIERS, add_card, add_event, invoices_of, make_meter

OCT = Period(2026, 10)
AFTER_OCT = datetime(2026, 11, 1, 1, 0, tzinfo=UTC)
API = "/api/v1/account/invoices"


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(AFTER_OCT + timedelta(hours=2))


@pytest.fixture
def api(client: TestClient, clock: FrozenClock, fake: FakeProvider) -> Iterator[TestClient]:
    with api_overrides(client, clock=clock, fake=fake):
        yield client


def customer(db: Session, api: TestClient, clock: FrozenClock, *, email: str, card: str | None) -> int:
    uid = make_user(db, email=email)
    if card is not None:
        add_card(db, uid, card)
    login_at(api, db, uid, clock.now())
    return uid


def bill(db: Session, fake: FakeProvider, user: int) -> Any:
    meter = make_meter(
        db, key=f"api.calls.{user}", name="API calls", unit="call", tiers=STANDARD_TIERS, product_name="Acme API"
    )
    add_event(db, user, meter, 5000, datetime(2026, 10, 10, tzinfo=UTC))
    invoicing.run(db, fake, period=OCT, now=AFTER_OCT)
    (invoice,) = invoices_of(db, user)
    return invoice


def use_card(db: Session, user: int, pm: str) -> None:
    db.execute(text("UPDATE payment_methods SET is_default = false WHERE user_id = :u"), {"u": user})
    add_card(db, user, pm)
    db.commit()


def pay(api: TestClient, invoice_id: int, key: str | None = "pay-key-000001") -> Any:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return api.post(f"{API}/{invoice_id}/pay", headers=headers)


def test_routes_require_login(client: TestClient) -> None:
    assert client.get(API).status_code == 401
    assert client.post(f"{API}/1/pay", headers={"Idempotency-Key": "pay-key-000001"}).status_code == 401


def test_list_shows_the_customers_invoices_with_retry_and_3ds(
    api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock
) -> None:
    other = make_user(db, email="other@example.com")
    add_card(db, other, "pm_card_mastercard")
    bill(db, fake, other)
    user = customer(db, api, clock, email="meg@example.com", card="pm_card_authentication_required")
    invoice = bill(db, fake, user)

    res = api.get(API)
    assert res.status_code == 200, res.text
    (item,) = res.json()["items"]
    assert res.json()["next_cursor"] is None
    secret = db.execute(
        text("SELECT client_secret FROM payments WHERE order_id = :o"), {"o": invoice.order_id}
    ).scalar_one()
    assert item["id"] == invoice.id and item["period"] == "2026-10" and item["status"] == "open"
    assert item["payable"] is True
    assert item["next_retry_at"] == (AFTER_OCT + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    assert item["payment_action"]["type"] == "requires_action"
    assert item["payment_action"]["client_secret"] == secret
    assert item["payment_action"]["amount_cents"] == item["total_cents"] > 0
    assert item["currency"] == "USD"


def test_pay_charges_the_default_card_once_per_key(
    api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock
) -> None:
    user = customer(db, api, clock, email="meg@example.com", card="pm_card_declined")
    invoice = bill(db, fake, user)
    use_card(db, user, "pm_card_visa")

    first = pay(api, invoice.id)
    assert first.status_code == 200, first.text
    assert first.json()["outcome"] == "charged"
    assert first.json()["invoice"]["status"] == "paid" and first.json()["invoice"]["payable"] is False
    again = pay(api, invoice.id)  # the same request retried
    assert again.status_code == 409 and again.json()["error"]["code"] == "invoice_not_payable"
    assert fake.count("charge") == 2  # the run's declined charge and this one


def test_same_key_after_a_decline_reports_the_same_attempt(
    api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock
) -> None:
    user = customer(db, api, clock, email="meg@example.com", card="pm_card_declined")
    invoice = bill(db, fake, user)
    first = pay(api, invoice.id)
    assert first.status_code == 200
    body = first.json()
    assert (body["outcome"], body["failure_code"]) == ("payment_failed", "card_declined")
    repeat = pay(api, invoice.id)
    assert repeat.json()["outcome"] == "payment_failed"
    assert fake.count("charge") == 2  # the run and one pay attempt: the repeat charged nothing
    # A failed pay request uses up no automatic retry and sends no email.
    assert invoices_of(db, user)[0].retry_count == 0
    mails = db.execute(text("SELECT count(*) FROM jobs WHERE payload->>'template' = 'invoice_payment_failed'"))
    assert mails.scalar_one() == 1

    use_card(db, user, "pm_card_visa")
    paid = pay(api, invoice.id, key="pay-key-000002")
    assert paid.json()["outcome"] == "charged"


def test_pay_requires_an_idempotency_key(api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock) -> None:
    user = customer(db, api, clock, email="meg@example.com", card="pm_card_declined")
    invoice = bill(db, fake, user)
    res = pay(api, invoice.id, key=None)
    assert res.status_code == 400 and res.json()["error"]["code"] == "idempotency_key_required"


def test_pay_someone_elses_invoice_is_404(api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock) -> None:
    owner = make_user(db, email="owner@example.com")
    add_card(db, owner, "pm_card_declined")
    invoice = bill(db, fake, owner)
    customer(db, api, clock, email="meg@example.com", card="pm_card_visa")
    res = pay(api, invoice.id)
    assert res.status_code == 404
    assert fake.count("charge") == 1


def test_pay_without_a_card_is_409(api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock) -> None:
    user = customer(db, api, clock, email="meg@example.com", card=None)
    invoice = bill(db, fake, user)
    res = pay(api, invoice.id)
    assert res.status_code == 409 and res.json()["error"]["code"] == "no_payment_method"


def test_pay_requires_action_returns_the_client_secret(
    api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock
) -> None:
    user = customer(db, api, clock, email="meg@example.com", card="pm_card_declined")
    invoice = bill(db, fake, user)
    use_card(db, user, "pm_card_authentication_required")
    res = pay(api, invoice.id)
    assert res.json()["outcome"] == "requires_action"
    action = res.json()["invoice"]["payment_action"]
    assert action is not None and action["client_secret"].endswith("_secret")


def test_pay_when_the_provider_is_down_is_502_and_the_same_key_replays(
    api: TestClient, db: Session, fake: FakeProvider, clock: FrozenClock
) -> None:
    from app.payments.provider import ProviderError

    user = customer(db, api, clock, email="meg@example.com", card="pm_card_declined")
    invoice = bill(db, fake, user)
    use_card(db, user, "pm_card_visa")
    fake.fail_next = ProviderError("api_connection_error", "network down")
    res = pay(api, invoice.id)
    assert res.status_code == 502 and res.json()["error"]["code"] == "payment_provider_error"
    again = pay(api, invoice.id)
    assert again.json()["outcome"] == "charged"
    assert fake.count("charge") == 2
