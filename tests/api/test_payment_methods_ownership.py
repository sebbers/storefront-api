"""Saving a card checks it belongs to the user's provider customer; removing a card survives
a provider outage (the detach is retried by a job)."""

from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.jobs.registry import get_handler
from app.payments.fake import FakeProvider
from app.payments.provider import CardDetails, ProviderError
from tests.factories.subscriptions import (
    T0,
    add_card,
    api_overrides,
    fake_provider,
    jobs_of,
    login_at,
    make_user,
    use_provider,
)

BASE = "/api/v1/account/payment-methods"


@dataclass(frozen=True)
class OwnedCard(CardDetails):
    customer_id: str | None = None


class OwnerReportingFake(FakeProvider):
    """A provider whose card details say which customer the card is attached to."""

    owners: dict[str, str | None]

    def get_payment_method(self, payment_method_id: str) -> CardDetails:
        card = super().get_payment_method(payment_method_id)
        return OwnedCard(card.id, card.brand, card.last4, card.exp_month, card.exp_year, self.owners.get(card.id))


class DetachDown(FakeProvider):
    down = True

    def detach_payment_method(self, payment_method_id: str) -> None:
        self.calls.append(("detach_payment_method", {"pm": payment_method_id}))
        if self.down:
            raise ProviderError("api_connection_error", "network down")


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(T0)


def owner_fake() -> OwnerReportingFake:
    fake = OwnerReportingFake(webhook_secret=fake_provider().webhook_secret)
    fake.owners = {}
    return fake


@pytest.fixture
def fake() -> OwnerReportingFake:
    return owner_fake()


@pytest.fixture
def api(client: TestClient, clock: FrozenClock, fake: FakeProvider) -> Iterator[TestClient]:
    with api_overrides(client, clock=clock, fake=fake):
        yield client


@pytest.fixture
def user(api: TestClient, db: Session, clock: FrozenClock) -> int:
    uid = make_user(db)
    login_at(api, db, uid, clock.now())
    db.execute(text("UPDATE users SET stripe_customer_id = :c WHERE id = :id"), {"c": f"cus_{uid}", "id": uid})
    return uid


def test_a_card_attached_to_the_users_customer_is_saved(api: TestClient, user: int, fake: OwnerReportingFake) -> None:
    fake.owners["pm_card_visa"] = f"cus_{user}"
    res = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"})
    assert res.status_code == 201, res.text
    assert res.json()["is_default"] is True


@pytest.mark.parametrize("owner", ["cus_someone_else", None])
def test_a_card_of_another_customer_or_none_is_422(
    api: TestClient, db: Session, user: int, fake: OwnerReportingFake, owner: str | None
) -> None:
    fake.owners["pm_card_visa"] = owner
    res = api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"})
    assert res.status_code == 422
    body = res.json()["error"]
    assert (body["code"], body["field"]) == ("payment_method_not_yours", "provider_payment_method_id")
    assert db.execute(text("SELECT count(*) FROM payment_methods WHERE user_id = :u"), {"u": user}).scalar_one() == 0


def test_a_user_without_a_customer_cannot_save_an_attached_card(
    api: TestClient, db: Session, user: int, fake: OwnerReportingFake
) -> None:
    db.execute(text("UPDATE users SET stripe_customer_id = NULL WHERE id = :id"), {"id": user})
    fake.owners["pm_card_visa"] = "cus_anyone"
    assert api.post(BASE, json={"provider_payment_method_id": "pm_card_visa"}).status_code == 422


def test_remove_survives_a_provider_outage_and_the_job_detaches_later(
    client: TestClient, db: Session, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = DetachDown(webhook_secret=fake_provider().webhook_secret)
    uid = make_user(db)
    a = add_card(db, uid, "pm_card_visa")
    with api_overrides(client, clock=clock, fake=fake):
        login_at(client, db, uid, clock.now())
        assert client.delete(f"{BASE}/{a}").status_code == 204
        assert client.get(BASE).json() == []
    (job,) = jobs_of(db, "payment_method_detach")
    assert job.payload == {"payment_method_id": a}

    use_provider(monkeypatch, fake)
    handler = get_handler("payment_method_detach")
    assert handler is not None
    with pytest.raises(ProviderError):  # still down: the queue retries
        handler(db, job.payload, clock)
    fake.down = False
    handler(db, job.payload, clock)
    assert [c for c in fake.calls if c[0] == "detach_payment_method"] == [
        ("detach_payment_method", {"pm": "pm_card_visa"})
    ] * 3


def test_the_detach_job_skips_a_card_added_back_meanwhile(
    db: Session, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = DetachDown(webhook_secret=fake_provider().webhook_secret)
    use_provider(monkeypatch, fake)
    uid = make_user(db)
    a = add_card(db, uid, "pm_card_visa")  # attached
    handler = get_handler("payment_method_detach")
    assert handler is not None
    handler(db, {"payment_method_id": a}, clock)
    assert fake.calls == []
