"""Public assignment endpoint and the admin experiments API."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import ratelimit
from app.domain.experiments import Variant, assign_variant
from tests.factories import login, make_user
from tests.factories.analytics import make_assignment, make_event, make_experiment, mount_admin_routers

AB = [{"key": "control", "weight": 50}, {"key": "treatment", "weight": 50}]
VID = "visitor-ffffffffffffffff"


@pytest.fixture(autouse=True)
def _limits() -> Iterator[None]:
    ratelimit.reset()
    yield
    ratelimit.reset()


@pytest.fixture
def admin(client: TestClient, db: Session) -> TestClient:
    mount_admin_routers(client)
    login(client, db, make_user(db, role="admin"))
    return client


# ---------- Public assignment ----------


def test_assignment_running_records_and_is_stable(client: TestClient, db: Session) -> None:
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    client.cookies.set("sf_vid", VID)
    first = client.get("/api/v1/experiments/pricing_page/assignment")
    assert first.status_code == 200
    expected = assign_variant("pricing_page", VID, [Variant("control", 50), Variant("treatment", 50)])
    assert first.json() == {"experiment_key": "pricing_page", "variant": expected, "recorded": True, "visitor_id": VID}
    assert client.get("/api/v1/experiments/pricing_page/assignment").json()["variant"] == expected
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 1


def test_assignment_without_cookie_sets_it_and_records_on_next_call(client: TestClient, db: Session) -> None:
    """A cookieless request (a crawler, a prefetcher, a script) gets a variant and a new sf_vid
    but no exposure row; the next request, carrying the cookie, records that same variant."""
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    res = client.get("/api/v1/experiments/pricing_page/assignment")
    vid = res.json()["visitor_id"]
    assert res.headers["set-cookie"].startswith(f"sf_vid={vid};")
    assert res.json()["recorded"] is False
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 0

    again = client.get("/api/v1/experiments/pricing_page/assignment")  # TestClient kept the cookie
    assert "set-cookie" not in again.headers
    assert (again.json()["variant"], again.json()["recorded"]) == (res.json()["variant"], True)
    stored = db.execute(text("SELECT visitor_id, variant FROM experiment_assignments")).one()
    assert tuple(stored) == (vid, res.json()["variant"])


def test_assignment_cookieless_loop_writes_nothing(client: TestClient, db: Session) -> None:
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    for _ in range(20):
        client.cookies.clear()
        assert client.get("/api/v1/experiments/pricing_page/assignment").status_code == 200
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 0


def test_assignment_is_rate_limited(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    client.cookies.set("sf_vid", VID)
    for _ in range(300):
        assert client.get("/api/v1/experiments/pricing_page/assignment").status_code == 200
    res = client.get("/api/v1/experiments/pricing_page/assignment")
    assert res.status_code == 429
    assert res.json()["error"]["code"] == "rate_limited"


def test_assignment_records_logged_in_user(client: TestClient, db: Session) -> None:
    uid = make_user(db)
    login(client, db, uid)
    client.cookies.set("sf_vid", VID)
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    client.get("/api/v1/experiments/pricing_page/assignment")
    assert db.execute(text("SELECT user_id FROM experiment_assignments")).scalar_one() == uid


def test_assignment_draft_returns_control(client: TestClient, db: Session) -> None:
    make_experiment(db, key="pricing_page", variants=[{"key": "base", "weight": 1}, {"key": "x", "weight": 99}])
    res = client.get("/api/v1/experiments/pricing_page/assignment")
    assert (res.json()["variant"], res.json()["recorded"]) == ("base", False)
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 0


def test_assignment_unknown_or_malformed_key(client: TestClient) -> None:
    res = client.get("/api/v1/experiments/nope/assignment")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "experiment_not_found"
    assert client.get("/api/v1/experiments/Bad Key/assignment").status_code == 422


# ---------- Admin ----------


def test_admin_requires_admin(client: TestClient, db: Session) -> None:
    mount_admin_routers(client)
    assert client.get("/api/v1/admin/experiments").status_code == 401
    login(client, db, make_user(db))
    assert client.get("/api/v1/admin/experiments").status_code == 403
    assert client.post("/api/v1/admin/experiments", json={"key": "k", "variants": AB}).status_code == 403


def test_admin_crud_lifecycle(admin: TestClient, db: Session) -> None:
    res = admin.post("/api/v1/admin/experiments", json={"key": "hero", "description": "copy", "variants": AB})
    assert res.status_code == 201
    x = res.json()
    assert (x["key"], x["status"], x["control"], x["started_at"]) == ("hero", "draft", "control", None)
    xid = x["id"]

    assert admin.get(f"/api/v1/admin/experiments/{xid}").json() == x
    patched = admin.patch(f"/api/v1/admin/experiments/{xid}", json={"variants": [*AB, {"key": "c", "weight": 5}]})
    assert patched.status_code == 200 and len(patched.json()["variants"]) == 3

    started = admin.post(f"/api/v1/admin/experiments/{xid}/start")
    assert started.status_code == 200 and started.json()["status"] == "running"
    again = admin.post(f"/api/v1/admin/experiments/{xid}/start")
    assert again.status_code == 409 and again.json()["error"]["code"] == "invalid_experiment_transition"
    frozen = admin.patch(f"/api/v1/admin/experiments/{xid}", json={"variants": AB})
    assert frozen.status_code == 409 and frozen.json()["error"]["code"] == "experiment_not_draft"
    assert admin.patch(f"/api/v1/admin/experiments/{xid}", json={"description": "d2"}).json()["description"] == "d2"
    assert admin.delete(f"/api/v1/admin/experiments/{xid}").status_code == 409

    stopped = admin.post(f"/api/v1/admin/experiments/{xid}/stop")
    assert stopped.json()["status"] == "stopped" and stopped.json()["stopped_at"] is not None
    actions = db.execute(
        text("SELECT action FROM audit_log WHERE entity_type = 'experiment' AND entity_id = :id ORDER BY id"),
        {"id": xid},
    ).scalars()
    assert list(actions) == [
        "experiment.create",
        "experiment.update",
        "experiment.start",
        "experiment.update",
        "experiment.stop",
    ]


def test_admin_create_errors(admin: TestClient) -> None:
    admin.post("/api/v1/admin/experiments", json={"key": "dup", "variants": AB})
    dup = admin.post("/api/v1/admin/experiments", json={"key": "dup", "variants": AB})
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "experiment_key_taken"
    one = admin.post("/api/v1/admin/experiments", json={"key": "one", "variants": AB[:1]})
    assert one.status_code == 422
    same = admin.post("/api/v1/admin/experiments", json={"key": "same", "variants": [AB[0], AB[0]]})
    assert same.status_code == 400 and same.json()["error"]["code"] == "duplicate_variant_key"
    bad_key = admin.post("/api/v1/admin/experiments", json={"key": "Not OK", "variants": AB})
    assert bad_key.status_code == 422


def test_admin_delete_draft_and_not_found(admin: TestClient) -> None:
    xid = admin.post("/api/v1/admin/experiments", json={"key": "temp", "variants": AB}).json()["id"]
    assert admin.delete(f"/api/v1/admin/experiments/{xid}").status_code == 204
    for res in (
        admin.get(f"/api/v1/admin/experiments/{xid}"),
        admin.post(f"/api/v1/admin/experiments/{xid}/start"),
        admin.get(f"/api/v1/admin/experiments/{xid}/results"),
        admin.delete(f"/api/v1/admin/experiments/{xid}"),
    ):
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "experiment_not_found"


def test_admin_list_with_cursor_and_filter(admin: TestClient) -> None:
    for i in range(3):
        admin.post("/api/v1/admin/experiments", json={"key": f"l{i}", "variants": AB})
    first = admin.get("/api/v1/admin/experiments", params={"limit": 2}).json()
    assert [x["key"] for x in first["items"]] == ["l2", "l1"]
    second = admin.get("/api/v1/admin/experiments", params={"limit": 2, "after": first["next_cursor"]}).json()
    assert [x["key"] for x in second["items"]] == ["l0"] and second["next_cursor"] is None
    assert admin.get("/api/v1/admin/experiments", params={"status": "running"}).json()["items"] == []
    assert admin.get("/api/v1/admin/experiments", params={"after": "%%%"}).status_code == 400


def test_admin_pricing_page_preset(admin: TestClient) -> None:
    first = admin.post("/api/v1/admin/experiments/presets/pricing-page")
    assert first.status_code == 200
    body = first.json()
    assert body["created"] is True
    assert body["experiment"]["key"] == "pricing_page"
    assert [v["key"] for v in body["experiment"]["variants"]] == ["control", "annual_first"]
    second = admin.post("/api/v1/admin/experiments/presets/pricing-page").json()
    assert second["created"] is False and second["experiment"]["id"] == body["experiment"]["id"]


def test_admin_results(admin: TestClient, db: Session) -> None:
    now = datetime.now(UTC)
    exp = make_experiment(db, key="res", variants=AB, status="running", started_at=now - timedelta(days=1))
    for i in range(10):
        make_assignment(db, exp, f"c{i}", "control", at=now - timedelta(hours=5))
        make_assignment(db, exp, f"t{i}", "treatment", at=now - timedelta(hours=5))
    for order_id, (v, cents) in enumerate((("c0", 1000), ("t0", 1000), ("t1", 2000), ("t2", 3000)), start=1):
        props = {"order_id": order_id, "total_cents": cents}
        make_event(db, v, "order_paid", at=now - timedelta(hours=1), properties=props)
    res = admin.get(f"/api/v1/admin/experiments/{exp}/results")
    assert res.status_code == 200
    body = res.json()
    control, treatment = body["variants"]
    assert (control["visitors"], control["conversions"], control["revenue_per_visitor_cents"]) == (10, 1, 100)
    assert control["comparison"] is None and control["currency"] == "USD"
    assert (treatment["visitors"], treatment["conversions"], treatment["revenue_cents"]) == (10, 3, 6000)
    assert treatment["conversion_rate"] == pytest.approx(0.3)
    assert treatment["revenue_per_visitor_cents"] == 600
    cmp = treatment["comparison"]
    assert cmp["diff"] == pytest.approx(0.2)
    assert set(cmp) == {"diff", "relative_lift", "z", "p_value", "ci_low", "ci_high", "significant"}
    assert "two-proportion z-test" in body["method"]


def test_admin_openapi(admin: TestClient) -> None:
    paths = admin.get("/api/v1/openapi.json").json()["paths"]
    ops = {
        ("get", "/api/v1/admin/experiments"): "adminListExperiments",
        ("post", "/api/v1/admin/experiments"): "adminCreateExperiment",
        ("get", "/api/v1/admin/experiments/{experiment_id}"): "adminGetExperiment",
        ("patch", "/api/v1/admin/experiments/{experiment_id}"): "adminUpdateExperiment",
        ("delete", "/api/v1/admin/experiments/{experiment_id}"): "adminDeleteExperiment",
        ("post", "/api/v1/admin/experiments/{experiment_id}/start"): "adminStartExperiment",
        ("post", "/api/v1/admin/experiments/{experiment_id}/stop"): "adminStopExperiment",
        ("get", "/api/v1/admin/experiments/{experiment_id}/results"): "adminGetExperimentResults",
        ("post", "/api/v1/admin/experiments/presets/pricing-page"): "adminEnsurePricingPageExperiment",
    }
    for (method, path), op in ops.items():
        assert paths[path][method]["operationId"] == op
        assert paths[path][method]["tags"] == ["admin", "experiments"]
