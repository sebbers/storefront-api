"""Account payment methods API: list, SetupIntent, add, default, remove."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.payments.fake import FakeProvider
from app.payments.provider import ProviderError
from tests.factories.subscriptions import (
    T0,
    add_card,
    api_overrides,
    fake_provider,
    login_at,
    make_recurring,
    make_subscription,
    make_user,
    sub_row,
)

BASE = "/api/v1/account/payment-methods"


@pytest.fixture
def fake() -> FakeProvider:
    return fake_provider()


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0)


@pytest.fixture
def api(client: TestClient, clock: FrozenClock, fake: FakeProvider) -> Iterator[TestClient]:
    with api_overrides(client, clock=clock, fake=fake):
        yield client


@pytest.fixture
def user(api: TestClient, db: Session, clock: FrozenClock) -> int:
    uid = make_user(db)
    login_at(api, db, uid, clock.now())
    return uid


def pm_rows(db: Session, user: int) -> list[object]:
    return list(db.execute(text("SELECT * FROM payment_methods WHERE user_id = :u ORDER BY id"), {"u": user}).all())


def test_routes_require_login(client: TestClient) -> None:
    assert client.get(BASE).status_code == 401
    assert client.post(f"{BASE}/setup-intent").status_code == 401
    assert client.post(BASE, json={"provider_payment_method_id": "pm_card_visa"}).status_code == 401


def test_list_default_first_and_hides_removed(api: TestClient, db: Session, user: int) -> None:
    other = add_card(db, user, "pm_card_mastercard", default=False)
    default = add_card(db, user, "pm_card_visa")
    gone = add_card(db, user, "pm_card_declined", default=False)
    db.execute(text("UPDATE payment_methods SET detached_at = now() WHERE id = :id"), {"id": gone})
    res = api.get(BASE)
    assert res.status_code == 200
    assert [(m["id"], m["is_default"]) for m in res.json()] == [(default, True), (other, False)]
    assert set(res.json()[0]) == {"id", "brand", "last4", "exp_month", "exp_year", "is_default", "created_at"}


def test_setup_intent_creates_the_customer_once_with_the_commerce_key(
    api: TestClient, db: Session, user: int, fake: FakeProvider
) -> None:
    res = api.post(f"{BASE}/setup-intent", headers={"Idempotency-Key": "setup-key-0001"})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["client_secret"].startswith(body["setup_intent_id"])
    assert ("customer", f"customer:{user}") in fake._by_key
    customer = db.execute(text("SELECT stripe_customer_id FROM users WHERE id = :u"), {"u": user}).scalar_one()
    assert customer and customer.startswith("cus_")

    again = api.post(f"{BASE}/setup-intent", headers={"Idempotency-Key": "setup-key-0001"})
    assert again.json() == body  # same key, same SetupIntent
    other = api.post(f"{BASE}/setup-intent")
    assert other.json()["setup_intent_id"] != body["setup_intent_id"]
    assert fake.count("customer") == 1 and fake.count("setup_intent") == 2


def test_setup_intent_reuses_an_existing_customer(api: TestClient, db: Session, user: int, fake: FakeProvider) -> None:
    db.execute(text("UPDATE users SET stripe_customer_id = 'cus_existing' WHERE id = :u"), {"u": user})
    assert api.post(f"{BASE}/setup-intent").status_code == 201
    assert fake.count("customer") == 0


def test_the_account_setup_intent_accepts_cards_only(api: TestClient, user: int, fake: FakeProvider) -> None:
    assert api.post(f"{BASE}/setup-intent").status_code == 201
    (_, call) = next(c for c in fake.calls if c[0] == "create_setup_intent")
    assert call["payment_method_types"] == ["card"]


def test_the_account_setup_intent_names_the_user_in_its_metadata(
    api: TestClient, user: int, fake: FakeProvider
) -> None:
    assert api.post(f"{BASE}/setup-intent").status_code == 201
    (_, call) = next(c for c in fake.calls if c[0] == "create_setup_intent")
    assert call["metadata"] == {"user_id": str(user)}


def test_setup_intent_provider_error_is_502(api: TestClient, user: int, fake: FakeProvider) -> None:
    fake.fail_next = ProviderError("api_error", "down")
    res = api.post(f"{BASE}/setup-intent")
    assert res.status_code == 502 and res.json()["error"]["code"] == "payment_provider_error"


def test_add_first_card_becomes_default_second_does_not(api: TestClient, db: Session, user: int) -> None:
    first = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"})
    assert first.status_code == 201, first.text
    assert (first.json()["brand"], first.json()["last4"], first.json()["is_default"]) == ("visa", "4242", True)
    assert (first.json()["exp_month"], first.json()["exp_year"]) == (12, 2030)
    second = api.post(BASE, json={"provider_payment_method_id": "pm_card_mastercard"})
    assert (second.json()["brand"], second.json()["is_default"]) == ("mastercard", False)
    assert [r.provider for r in pm_rows(db, user)] == ["fake", "fake"]  # type: ignore[attr-defined]


def test_adding_the_same_card_twice_returns_it(api: TestClient, db: Session, user: int) -> None:
    a = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"}).json()
    b = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"}).json()
    assert a["id"] == b["id"] and len(pm_rows(db, user)) == 1


def test_a_removed_card_can_be_added_back(api: TestClient, db: Session, user: int) -> None:
    pm = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"}).json()
    assert api.delete(f"{BASE}/{pm['id']}").status_code == 204
    back = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"})
    assert back.status_code == 201 and back.json()["id"] == pm["id"] and back.json()["is_default"] is True
    assert api.get(BASE).json()[0]["id"] == pm["id"]


def test_someone_elses_card_is_409(api: TestClient, db: Session, user: int) -> None:
    add_card(db, make_user(db), "pm_card_visa")
    res = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"})
    assert res.status_code == 409 and res.json()["error"]["code"] == "payment_method_taken"


def test_add_validates_the_body(api: TestClient, user: int) -> None:
    assert api.post(BASE, json={"provider_payment_method_id": ""}).status_code == 422
    assert api.post(BASE, json={}).status_code == 422


def test_set_default(api: TestClient, db: Session, user: int) -> None:
    a = add_card(db, user, "pm_card_visa")
    b = add_card(db, user, "pm_card_mastercard", default=False)
    res = api.post(f"{BASE}/{b}/default")
    assert res.status_code == 200 and res.json()["is_default"] is True
    assert {m["id"]: m["is_default"] for m in api.get(BASE).json()} == {a: False, b: True}
    assert api.post(f"{BASE}/{b}/default").status_code == 200  # already default


def test_set_default_on_someone_elses_or_unknown_card_is_404(api: TestClient, db: Session, user: int) -> None:
    theirs = add_card(db, make_user(db), "pm_card_visa")
    assert api.post(f"{BASE}/{theirs}/default").status_code == 404
    res = api.post(f"{BASE}/999999999/default")
    assert res.status_code == 404 and res.json()["error"]["code"] == "payment_method_not_found"


def test_delete_detaches_at_the_provider_and_promotes_another_default(
    api: TestClient, db: Session, user: int, fake: FakeProvider
) -> None:
    a = add_card(db, user, "pm_card_visa")
    b = add_card(db, user, "pm_card_mastercard", default=False)
    res = api.delete(f"{BASE}/{a}")
    assert res.status_code == 204 and res.content == b""
    assert ("detach_payment_method", {"pm": "pm_card_visa"}) in fake.calls
    assert [(m["id"], m["is_default"]) for m in api.get(BASE).json()] == [(b, True)]
    assert db.execute(text("SELECT detached_at FROM payment_methods WHERE id = :id"), {"id": a}).scalar_one()


def test_delete_the_only_card_of_a_live_subscription_is_409(
    api: TestClient, db: Session, user: int, fake: FakeProvider
) -> None:
    card = add_card(db, user)
    _, price = make_recurring(db)
    make_subscription(db, user, price, payment_method_id=card)
    res = api.delete(f"{BASE}/{card}")
    assert res.status_code == 409 and res.json()["error"]["code"] == "payment_method_in_use"
    assert not any(c[0] == "detach_payment_method" for c in fake.calls)


def test_delete_a_subscription_card_moves_the_subscription_to_the_other_card(
    api: TestClient, db: Session, user: int
) -> None:
    card = add_card(db, user, "pm_card_visa", default=False)
    other = add_card(db, user, "pm_card_mastercard")
    _, price = make_recurring(db)
    sid = make_subscription(db, user, price, payment_method_id=card)
    _, price2 = make_recurring(db)
    ended = make_subscription(db, user, price2, payment_method_id=card, status="canceled")
    assert api.delete(f"{BASE}/{card}").status_code == 204
    assert sub_row(db, sid).payment_method_id == other
    assert sub_row(db, ended).payment_method_id == card  # history untouched


def test_delete_a_card_no_live_subscription_uses(api: TestClient, db: Session, user: int) -> None:
    card = add_card(db, user)
    _, price = make_recurring(db)
    make_subscription(db, user, price, payment_method_id=card, status="canceled")
    assert api.delete(f"{BASE}/{card}").status_code == 204
    assert api.get(BASE).json() == []


def test_delete_someone_elses_card_is_404(api: TestClient, db: Session, user: int) -> None:
    theirs = add_card(db, make_user(db), "pm_card_visa")
    assert api.delete(f"{BASE}/{theirs}").status_code == 404


def test_openapi_operation_ids(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    ops = {m["operationId"] for p, item in paths.items() if "/account/payment-methods" in p for m in item.values()}
    assert ops == {
        "listPaymentMethods",
        "createSetupIntent",
        "addPaymentMethod",
        "setDefaultPaymentMethod",
        "deletePaymentMethod",
    }
