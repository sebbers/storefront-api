"""POST /events and /events/batch, and the sf_vid visitor cookie."""

from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from structlog.testing import CapturingLogger

from app import ratelimit
from app.api import events as events_api
from tests.factories import login, make_user

VID = "visitor-eeeeeeeeeeeeeeee"


@pytest.fixture(autouse=True)
def _limits() -> Iterator[None]:
    ratelimit.reset()
    yield
    ratelimit.reset()


def stored(db: Session) -> list[tuple[str, str, int | None]]:
    rows = db.execute(text("SELECT visitor_id, name, user_id FROM events ORDER BY id")).all()
    return [(r.visitor_id, r.name, r.user_id) for r in rows]


def test_event_sets_visitor_cookie_when_missing(client: TestClient, db: Session) -> None:
    res = client.post("/api/v1/events", json={"name": "page_view", "properties": {"path": "/"}})
    assert res.status_code == 202
    body = res.json()
    cookie = res.headers["set-cookie"]
    assert cookie.startswith(f"sf_vid={body['visitor_id']};")
    assert "Max-Age=31536000" in cookie and "SameSite=lax" in cookie and "HttpOnly" not in cookie
    assert body["accepted"] == 1
    assert body["visitor_minted"] is True
    assert stored(db) == [(body["visitor_id"], "page_view", None)]


def test_missing_cookie_is_logged_as_a_broken_middleware_contract(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    logger = CapturingLogger()
    monkeypatch.setattr(events_api, "log", logger)
    client.post("/api/v1/events", json={"name": "page_view"}, headers={"User-Agent": "probe/1"})
    assert [(c.method_name, c.args) for c in logger.calls] == [("warning", ("analytics.visitor_cookie_missing",))]
    assert logger.calls[0].kwargs == {"path": "/api/v1/events", "invalid_cookie": False, "user_agent": "probe/1"}


def test_present_cookie_is_not_logged_or_flagged(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    logger = CapturingLogger()
    monkeypatch.setattr(events_api, "log", logger)
    client.cookies.set("sf_vid", VID)
    res = client.post("/api/v1/events/batch", json={"events": [{"name": "page_view"}]})
    assert res.json()["visitor_minted"] is False
    assert logger.calls == []


def test_event_reuses_existing_cookie(client: TestClient, db: Session) -> None:
    client.cookies.set("sf_vid", VID)
    res = client.post("/api/v1/events", json={"name": "pricing_view"})
    assert res.status_code == 202
    assert res.json()["visitor_id"] == VID
    assert "set-cookie" not in res.headers
    assert stored(db) == [(VID, "pricing_view", None)]


def test_invalid_cookie_is_replaced(client: TestClient) -> None:
    client.cookies.set("sf_vid", "bad")
    res = client.post("/api/v1/events", json={"name": "page_view"})
    assert res.json()["visitor_id"] != "bad"
    assert res.json()["visitor_minted"] is True
    assert "sf_vid=" in res.headers["set-cookie"]


def test_event_records_logged_in_user(client: TestClient, db: Session) -> None:
    uid = make_user(db)
    login(client, db, uid)
    client.cookies.set("sf_vid", VID)
    client.post("/api/v1/events", json={"name": "signup"})
    assert stored(db) == [(VID, "signup", uid)]


@pytest.mark.parametrize(
    "body",
    [
        {"name": "order_paid"},  # server-only
        {"name": "made_up"},
        {"properties": {}},
        {"name": "page_view", "properties": {"blob": "x" * 5000}},
        {"name": "page_view", "properties": ["not", "an", "object"]},
    ],
)
def test_event_validation(client: TestClient, db: Session, body: dict[str, object]) -> None:
    res = client.post("/api/v1/events", json=body)
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "invalid_request"
    assert stored(db) == []


def test_batch(client: TestClient, db: Session) -> None:
    client.cookies.set("sf_vid", VID)
    names = ["page_view", "product_view", "add_to_cart", "checkout_started"]
    res = client.post("/api/v1/events/batch", json={"events": [{"name": n} for n in names]})
    assert res.status_code == 202
    assert res.json() == {"accepted": 4, "visitor_id": VID, "visitor_minted": False}
    assert [r[1] for r in stored(db)] == names


def test_batch_limits(client: TestClient, db: Session) -> None:
    too_many = client.post("/api/v1/events/batch", json={"events": [{"name": "page_view"}] * 51})
    assert too_many.status_code == 422
    empty = client.post("/api/v1/events/batch", json={"events": []})
    assert empty.status_code == 422
    one_bad = client.post("/api/v1/events/batch", json={"events": [{"name": "page_view"}, {"name": "order_paid"}]})
    assert one_bad.status_code == 422
    assert stored(db) == []
    assert client.post("/api/v1/events/batch", json={"events": [{"name": "page_view"}] * 50}).status_code == 202


def test_events_are_rate_limited(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Freeze the fixed window so the test can't straddle a minute boundary.
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    for _ in range(300):
        assert client.post("/api/v1/events", json={"name": "page_view"}).status_code == 202
    res = client.post("/api/v1/events", json={"name": "page_view"})
    assert res.status_code == 429
    assert res.json()["error"]["code"] == "rate_limited"


def test_events_need_csrf_header(client: TestClient) -> None:
    res = client.post("/api/v1/events", json={"name": "page_view"}, headers={"X-Requested-With": ""})
    assert res.status_code == 403


def test_openapi_operation_ids(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    assert paths["/api/v1/events"]["post"]["operationId"] == "trackEvent"
    assert paths["/api/v1/events/batch"]["post"]["operationId"] == "trackEventsBatch"
    assert paths["/api/v1/events"]["post"]["tags"] == ["analytics"]
    get = paths["/api/v1/experiments/{key}/assignment"]["get"]
    assert (get["operationId"], get["tags"]) == ("getExperimentAssignment", ["experiments"])


def test_events_rate_limit_cannot_be_dodged_with_spoofed_forwarded_for(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    statuses = [
        client.post(
            "/api/v1/events", json={"name": "page_view"}, headers={"X-Forwarded-For": f"203.0.113.{i % 250}, 10.0.0.1"}
        ).status_code
        for i in range(301)
    ]
    assert statuses[-1] == 429
