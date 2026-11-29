"""API: POST /usage/events, POST /usage/events/batch, GET /account/usage."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from tests.factories import login, make_user
from tests.factories.auth import freeze
from tests.factories.usage import STANDARD_TIERS, add_event, make_meter

EVENTS = "/api/v1/usage/events"


@pytest.fixture
def clock(client: TestClient) -> FrozenClock:
    return freeze(client, datetime.now(UTC).replace(microsecond=0))


@pytest.fixture
def user(client: TestClient, db: Session, clock: FrozenClock) -> int:
    uid = make_user(db)
    login(client, db, uid)
    return uid


@pytest.fixture
def meter(db: Session) -> int:
    return make_meter(db, key="api.calls", name="API calls", unit="call", tiers=STANDARD_TIERS, product_name="Acme API")


def body(key: str = "client-key-0001", qty: int = 10, **extra: object) -> dict[str, object]:
    return {"meter_key": "api.calls", "quantity": qty, "idempotency_key": key, **extra}


def test_requires_login(client: TestClient, meter: int) -> None:
    assert client.post(EVENTS, json=body()).status_code == 401
    assert client.get("/api/v1/account/usage").status_code == 401


def test_record_event_201_then_duplicate_200(client: TestClient, user: int, meter: int, clock: FrozenClock) -> None:
    at = (clock.now() - timedelta(minutes=10)).isoformat()
    first = client.post(EVENTS, json=body(occurred_at=at))
    assert first.status_code == 201, first.text
    out = first.json()
    assert out["meter_key"] == "api.calls"
    assert out["quantity"] == 10
    assert out["billed"] is False
    assert datetime.fromisoformat(out["occurred_at"]) == datetime.fromisoformat(at)

    again = client.post(EVENTS, json=body(occurred_at=at))
    assert again.status_code == 200
    assert again.json() == out


def test_conflicting_payload_is_409(client: TestClient, user: int, meter: int) -> None:
    assert client.post(EVENTS, json=body()).status_code == 201
    res = client.post(EVENTS, json=body(qty=11))
    assert res.status_code == 409
    assert res.json()["error"] == {
        "code": "idempotency_key_conflict",
        "message": "This idempotency_key was already used for a different usage event",
        "field": "idempotency_key",
    }


def test_unknown_or_inactive_meter_is_404(client: TestClient, db: Session, user: int) -> None:
    make_meter(db, key="old.meter", active=False)
    for key in ("missing.meter", "old.meter"):
        res = client.post(EVENTS, json={**body(), "meter_key": key})
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "meter_not_found"


def test_occurred_at_window(client: TestClient, user: int, meter: int, clock: FrozenClock) -> None:
    future = (clock.now() + timedelta(minutes=6)).isoformat()
    res = client.post(EVENTS, json=body("client-key-0001", occurred_at=future))
    assert (res.status_code, res.json()["error"]["code"]) == (422, "occurred_at_in_future")
    old = (clock.now() - timedelta(days=36)).isoformat()
    res = client.post(EVENTS, json=body("client-key-0002", occurred_at=old))
    assert (res.status_code, res.json()["error"]["code"]) == (422, "occurred_at_too_old")


@pytest.mark.parametrize(
    "bad",
    [
        {"quantity": -1},
        {"quantity": 1.5},
        {"quantity": "10"},
        {"quantity": 10**13},
        {"idempotency_key": "short"},
        {"occurred_at": "2026-11-01T10:00:00"},  # no timezone
        {"meter_key": "Not A Key"},
        {"extra_field": 1},
    ],
)
def test_malformed_body_is_422(client: TestClient, user: int, meter: int, bad: dict[str, object]) -> None:
    res = client.post(EVENTS, json={**body(), **bad})
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "invalid_request"


def test_batch(client: TestClient, user: int, meter: int) -> None:
    client.post(EVENTS, json=body("already-sent-1", qty=1))
    res = client.post(
        f"{EVENTS}/batch",
        json={
            "events": [
                body("batch-key-0001", qty=3),
                body("already-sent-1", qty=1),
                body("already-sent-1", qty=2),
                {**body("batch-key-0002"), "meter_key": "missing"},
            ]
        },
    )
    assert res.status_code == 200, res.text
    out = res.json()
    assert (out["created"], out["duplicates"], out["rejected"]) == (1, 1, 2)
    assert [r["status"] for r in out["results"]] == ["created", "duplicate", "rejected", "rejected"]
    assert out["results"][0]["event"]["quantity"] == 3
    assert out["results"][2]["error"]["code"] == "idempotency_key_conflict"
    assert out["results"][3]["error"] == {
        "code": "meter_not_found",
        "message": "Meter not found",
        "field": None,
    }


def test_batch_limits(client: TestClient, user: int, meter: int) -> None:
    assert client.post(f"{EVENTS}/batch", json={"events": []}).status_code == 422
    too_many = [body(f"batch-key-{i:05d}") for i in range(501)]
    assert client.post(f"{EVENTS}/batch", json={"events": too_many}).status_code == 422
    exactly = [body(f"batch-key-{i:05d}", qty=1) for i in range(500)]
    res = client.post(f"{EVENTS}/batch", json={"events": exactly})
    assert res.status_code == 200
    assert res.json()["created"] == 500


def test_account_usage(client: TestClient, db: Session, user: int, meter: int, clock: FrozenClock) -> None:
    start = clock.now().replace(day=1, hour=0, minute=0, second=0)
    add_event(db, user, meter, 12_345, start)
    other = make_user(db)
    add_event(db, other, meter, 99_999, start)  # someone else's usage
    res = client.get("/api/v1/account/usage")
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["period"] == f"{start.year:04d}-{start.month:02d}"
    assert datetime.fromisoformat(out["period_start"]) == start
    assert out["currency"] == "USD"
    (m,) = [m for m in out["meters"] if m["meter_key"] == "api.calls"]
    assert m["quantity"] == 12_345
    assert m["events"] == 1
    assert m["product_name"] == "Acme API"
    assert m["estimated_cents"] == 9000 * 2 + 2345
    assert m["tiers"] == STANDARD_TIERS
    (month,) = m["months"]
    assert (month["period"], month["events"], month["already_billed"], month["quantity"]) == (
        out["period"],
        1,
        0,
        12_345,
    )
    assert [b["units"] for b in month["tiers"]] == [1000, 9000, 2345]
    assert out["estimated_cents"] == 20_345


def test_account_usage_without_usage(client: TestClient, db: Session, user: int, meter: int) -> None:
    out = client.get("/api/v1/account/usage").json()
    assert out["estimated_cents"] == 0
    assert all(m["quantity"] == 0 for m in out["meters"])
