"""Every admin-ops route is admin-only: 401 anonymous, 403 for a customer, and declared with
an operation id, the admin tag and a response model in the OpenAPI schema."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.main import create_app
from tests.factories import login, make_user

OPS_ROUTES = [
    ("GET", "/admin/orders", "listAdminOrders"),
    ("GET", "/admin/orders/1", "getAdminOrder"),
    ("GET", "/admin/customers", "listAdminCustomers"),
    ("GET", "/admin/customers/1", "getAdminCustomer"),
    ("POST", "/admin/customers/1/sessions/revoke", "revokeCustomerSessions"),
    ("POST", "/admin/customers/1/grant", "grantCustomerProduct"),
    ("GET", "/admin/webhook-events", "listAdminWebhookEvents"),
    ("GET", "/admin/webhook-events/1", "getAdminWebhookEvent"),
    ("POST", "/admin/webhook-events/1/replay", "replayWebhookEvent"),
    ("GET", "/admin/jobs", "listAdminJobs"),
    ("GET", "/admin/jobs/stats", "getAdminJobStats"),
    ("GET", "/admin/jobs/1", "getAdminJob"),
    ("POST", "/admin/jobs/1/retry", "retryAdminJob"),
    ("GET", "/admin/audit", "listAdminAudit"),
]


@pytest.mark.parametrize(("method", "path", "op"), OPS_ROUTES)
def test_customers_get_403(client: TestClient, db: Session, method: str, path: str, op: str) -> None:
    login(client, db, make_user(db))
    res = client.request(method, f"/api/v1{path}", json={"price_id": 1})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "forbidden"


@pytest.mark.parametrize(("method", "path", "op"), OPS_ROUTES)
def test_anonymous_gets_401(client: TestClient, method: str, path: str, op: str) -> None:
    res = client.request(method, f"/api/v1{path}", json={"price_id": 1})
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "unauthorized"


def test_openapi_contract() -> None:
    schema = create_app().openapi()
    for method, path, op in OPS_ROUTES:
        template = path.replace("/1", "/{x}")
        matches = [
            v[method.lower()]
            for p, v in schema["paths"].items()
            if p.startswith("/api/v1/admin/")
            and method.lower() in v
            and p.replace("{order_id}", "{x}")
            .replace("{customer_id}", "{x}")
            .replace("{event_id}", "{x}")
            .replace("{job_id}", "{x}")
            == f"/api/v1{template}"
        ]
        assert len(matches) == 1, path
        operation = matches[0]
        assert operation["operationId"] == op
        assert "admin" in operation["tags"]
        ok = next(code for code in operation["responses"] if code.startswith("2"))
        assert "$ref" in str(operation["responses"][ok]["content"]["application/json"]["schema"]), op
        assert "403" in operation["responses"]
