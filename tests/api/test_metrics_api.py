"""GET /admin/metrics."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.main import create_app
from tests.factories import login, make_user
from tests.factories.analytics import make_paid_order, make_refund, mount_admin_routers


@pytest.fixture
def admin(client: TestClient, db: Session) -> TestClient:
    mount_admin_routers(client)
    login(client, db, make_user(db, role="admin"))
    return client


def test_metrics_shape_and_values(admin: TestClient, db: Session) -> None:
    uid = make_user(db)
    order = make_paid_order(db, uid, total_cents=4000, paid_at=datetime(2026, 3, 1, 12, tzinfo=UTC))
    make_paid_order(db, uid, total_cents=1000, paid_at=datetime(2026, 3, 3, 12, tzinfo=UTC))
    make_refund(db, order, 1000, at=datetime(2026, 3, 3, 13, tzinfo=UTC))
    res = admin.get("/api/v1/admin/metrics", params={"from": "2026-03-01", "to": "2026-03-03"})
    assert res.status_code == 200
    body = res.json()
    assert (body["from"], body["to"], body["currency"]) == ("2026-03-01", "2026-03-03", "USD")
    assert [(d["day"], d["net_cents"]) for d in body["days"]] == [
        ("2026-03-01", 4000),
        ("2026-03-02", 0),
        ("2026-03-03", 0),
    ]
    assert body["totals"] == {"orders": 2, "gross_cents": 5000, "refunds_cents": 1000, "net_cents": 4000}
    assert body["refunds"] == {"count": 1, "total_cents": 1000}
    assert body["churn"] == {"active_at_start": 0, "churned": 0, "rate": None}
    assert [s["step"] for s in body["funnel"]] == ["page_view", "add_to_cart", "checkout_started", "order_paid"]
    assert set(body) == {
        "from",
        "to",
        "currency",
        "days",
        "totals",
        "mrr_cents",
        "active_subscriptions",
        "churn",
        "refunds",
        "top_products",
        "funnel",
    }


def test_metrics_defaults_to_last_30_days(admin: TestClient) -> None:
    body = admin.get("/api/v1/admin/metrics").json()
    assert len(body["days"]) == 30


@pytest.mark.parametrize(
    ("params", "status", "code"),
    [
        ({"from": "2026-03-05", "to": "2026-03-01"}, 400, "invalid_range"),
        ({"from": "2024-01-01", "to": "2026-03-01"}, 400, "range_too_long"),
        ({"from": "yesterday"}, 422, "invalid_request"),
    ],
)
def test_metrics_bad_ranges(admin: TestClient, params: dict[str, str], status: int, code: str) -> None:
    res = admin.get("/api/v1/admin/metrics", params=params)
    assert res.status_code == status
    assert res.json()["error"]["code"] == code


def test_metrics_requires_admin(client: TestClient, db: Session) -> None:
    mount_admin_routers(client)
    assert client.get("/api/v1/admin/metrics").status_code == 401
    login(client, db, make_user(db))
    assert client.get("/api/v1/admin/metrics").status_code == 403


def test_metrics_openapi(admin: TestClient) -> None:
    op = admin.get("/api/v1/openapi.json").json()["paths"]["/api/v1/admin/metrics"]["get"]
    assert op["operationId"] == "adminGetMetrics"
    assert op["tags"] == ["admin", "analytics"]
    assert {p["name"] for p in op["parameters"]} == {"from", "to"}


@pytest.mark.xfail(
    strict=True,
    reason="app/api/admin/__init__.py is missing (foundation path), so router discovery skips app/api/admin/ "
    "and the running app has no admin experiments or metrics routes. Remove this marker once the file exists.",
)
def test_admin_analytics_routes_are_mounted_in_the_real_app() -> None:
    """Against a fresh create_app(), without mount_admin_routers: what production serves."""
    paths = create_app().openapi()["paths"]
    assert "/api/v1/admin/metrics" in paths
    assert "/api/v1/admin/experiments" in paths
    assert "/api/v1/admin/experiments/{experiment_id}/results" in paths
