"""Public assignment endpoint and the admin experiments API."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session
from structlog.testing import CapturingLogger

from app import ratelimit
from app.api import events as events_api
from app.api.experiments import EXPOSURE_BUDGET, NEW_EXPOSURE_WINDOW_SECONDS, NEW_EXPOSURES_PER_IP
from app.domain.experiments import Variant, assign_variant
from tests.factories import login, make_user
from tests.factories.analytics import make_assignment, make_event, make_experiment, mount_admin_routers
from tests.factories.auth import freeze

AB = [{"key": "control", "weight": 50}, {"key": "treatment", "weight": 50}]
VID = "visitor-ffffffffffffffff"


@pytest.fixture(autouse=True)
def _limits() -> Iterator[None]:
    ratelimit.reset()
    EXPOSURE_BUDGET.reset()
    yield
    ratelimit.reset()
    EXPOSURE_BUDGET.reset()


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
    assert first.json() == {
        "experiment_key": "pricing_page",
        "variant": expected,
        "recorded": True,
        "visitor_id": VID,
        "visitor_minted": False,
    }
    assert client.get("/api/v1/experiments/pricing_page/assignment").json()["variant"] == expected
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 1


def test_assignment_records_exposure_on_the_first_request(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix for post-treatment selection: the very first request counts, cookie or not. A
    request without sf_vid gets a minted id (set as a cookie, flagged, logged) and its exposure
    is recorded under that id with the variant returned."""
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    logger = CapturingLogger()
    monkeypatch.setattr(events_api, "log", logger)
    res = client.get("/api/v1/experiments/pricing_page/assignment")
    body = res.json()
    vid = body["visitor_id"]
    assert res.headers["set-cookie"].startswith(f"sf_vid={vid};")
    assert (body["recorded"], body["visitor_minted"]) == (True, True)
    assert [(c.method_name, c.args[0]) for c in logger.calls] == [("warning", "analytics.visitor_cookie_missing")]
    stored = db.execute(text("SELECT visitor_id, variant FROM experiment_assignments")).one()
    assert tuple(stored) == (vid, body["variant"])

    again = client.get("/api/v1/experiments/pricing_page/assignment")  # TestClient kept the cookie
    assert "set-cookie" not in again.headers
    assert (again.json()["variant"], again.json()["recorded"], again.json()["visitor_minted"]) == (
        body["variant"],
        True,
        False,
    )
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == 1


def test_visitor_who_never_returns_is_still_counted(client: TestClient, db: Session) -> None:
    """The stage 1 rule dropped every one-request visitor; whether a visitor comes back is
    affected by what they saw, so dropping them biased the arms. Each one now counts."""
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    seen = []
    for i in range(10):
        client.cookies.set("sf_vid", f"one-shot-visitor-{i:08d}")
        seen.append(client.get("/api/v1/experiments/pricing_page/assignment").json()["variant"])
    rows = db.execute(text("SELECT variant FROM experiment_assignments ORDER BY visitor_id")).scalars().all()
    assert sorted(rows) == sorted(seen) and len(rows) == 10


def test_middleware_contract_one_visitor_across_events_and_assignment(client: TestClient, db: Session) -> None:
    """With sf_vid set by the frontend middleware before the first call, /events and the
    assignment (fired in parallel on the first page view) see the same visitor, and the
    exposure recorded is the variant returned; neither response sets a cookie."""
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    client.cookies.set("sf_vid", VID)
    ev = client.post("/api/v1/events", json={"name": "page_view"})
    asg = client.get("/api/v1/experiments/pricing_page/assignment")
    assert "set-cookie" not in ev.headers and "set-cookie" not in asg.headers
    assert ev.json()["visitor_id"] == asg.json()["visitor_id"] == VID
    assert not ev.json()["visitor_minted"] and not asg.json()["visitor_minted"]
    row = db.execute(text("SELECT visitor_id, variant FROM experiment_assignments")).one()
    assert tuple(row) == (VID, asg.json()["variant"])
    assert db.execute(text("SELECT visitor_id FROM events")).scalar_one() == VID


def test_assignment_new_exposures_are_budgeted_per_ip(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spoofing: a client sending a fresh well-formed sf_vid on every request. After the IP's
    budget of new exposures, the variant is still returned (the hash for that id) but nothing
    is recorded; visitors already recorded keep working and spend nothing."""
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    client.cookies.set("sf_vid", VID)
    assert client.get("/api/v1/experiments/pricing_page/assignment").json()["recorded"] is True

    results = []
    for i in range(NEW_EXPOSURES_PER_IP + 10):
        vid = f"spoofed-visitor-{i:08d}"
        client.cookies.set("sf_vid", vid)
        res = client.get("/api/v1/experiments/pricing_page/assignment")
        assert res.status_code == 200
        body = res.json()
        assert body["variant"] == assign_variant(
            "pricing_page", vid, [Variant("control", 50), Variant("treatment", 50)]
        )
        results.append(body["recorded"])
    assert results == [True] * (NEW_EXPOSURES_PER_IP - 1) + [False] * 11
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == NEW_EXPOSURES_PER_IP

    client.cookies.set("sf_vid", VID)  # an already-recorded visitor is unaffected
    assert client.get("/api/v1/experiments/pricing_page/assignment").json()["recorded"] is True


def test_cookieless_loop_is_bounded_by_the_exposure_budget(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    for _ in range(NEW_EXPOSURES_PER_IP * 2):
        client.cookies.clear()
        assert client.get("/api/v1/experiments/pricing_page/assignment").status_code == 200
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == NEW_EXPOSURES_PER_IP


def test_exposure_budget_is_per_ip_per_experiment_and_per_window(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    monkeypatch.setattr(ratelimit, "get_settings", lambda: SimpleNamespace(trust_proxy=True))
    clock = freeze(client, datetime(2027, 1, 4, 12, 0, tzinfo=UTC))
    for key in ("pricing_page", "hero"):
        make_experiment(db, key=key, variants=AB, status="running", started_at=datetime.now(UTC))
    counter = iter(range(10_000))

    def fresh(key: str, ip: str) -> bool:
        client.cookies.set("sf_vid", f"budget-visitor-{next(counter):08d}")
        res = client.get(f"/api/v1/experiments/{key}/assignment", headers={"Fly-Client-IP": ip})
        return bool(res.json()["recorded"])

    assert all(fresh("pricing_page", "198.51.100.1") for _ in range(NEW_EXPOSURES_PER_IP))
    assert not fresh("pricing_page", "198.51.100.1")
    assert fresh("pricing_page", "198.51.100.2")  # another IP has its own budget
    assert fresh("hero", "198.51.100.1")  # another experiment has its own budget
    clock.advance(seconds=NEW_EXPOSURE_WINDOW_SECONDS)  # next window
    assert fresh("pricing_page", "198.51.100.1")


def test_throttled_visitor_stays_unrecorded_after_the_window(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding: a NAT visitor refused by the budget who comes back after the window was
    recorded then, with assigned_at after the visit where they saw the variant (and perhaps
    bought). Only returners got counted: post-treatment selection. Now they stay out."""
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    clock = freeze(client, datetime(2027, 1, 4, 12, 0, tzinfo=UTC))
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    for i in range(NEW_EXPOSURES_PER_IP):
        client.cookies.set("sf_vid", f"office-visitor-{i:08d}")
        assert client.get("/api/v1/experiments/pricing_page/assignment").json()["recorded"] is True
    late = "office-visitor-latecomer"
    client.cookies.set("sf_vid", late)
    first = client.get("/api/v1/experiments/pricing_page/assignment").json()
    assert first["recorded"] is False
    clock.advance(seconds=NEW_EXPOSURE_WINDOW_SECONDS * 3)
    again = client.get("/api/v1/experiments/pricing_page/assignment").json()
    assert (again["recorded"], again["variant"]) == (False, first["variant"])
    stored = db.execute(
        text("SELECT count(*) FROM experiment_assignments WHERE visitor_id = :v"), {"v": late}
    ).scalar_one()
    assert stored == 0
    client.cookies.set("sf_vid", "office-visitor-next-window")  # the refilled budget serves new visitors
    assert client.get("/api/v1/experiments/pricing_page/assignment").json()["recorded"] is True


def test_exposure_budget_survives_the_shared_ratelimit_store_cleanup(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding: in app.ratelimit's shared store, a 60 s limiter's cleanup (past 50k
    keys) deletes every key with a smaller window index, which is every 600 s counter, so the
    budget kept resetting on a busy site. The budget now has its own store."""
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    freeze(client, datetime(2027, 1, 4, 12, 0, tzinfo=UTC))
    make_experiment(db, key="pricing_page", variants=AB, status="running", started_at=datetime.now(UTC))
    for i in range(NEW_EXPOSURES_PER_IP):
        client.cookies.set("sf_vid", f"busy-visitor-{i:08d}")
        assert client.get("/api/v1/experiments/pricing_page/assignment").json()["recorded"] is True
    window_60 = 1_800_000_000 // 60
    with ratelimit._lock:  # a busy site: many other clients' 60 s counters
        for i in range(50_001):
            ratelimit._hits[("events", f"10.{i // 65536}.{i // 256 % 256}.{i % 256}", window_60)] = 1
    client.cookies.set("sf_vid", "busy-visitor-after-cleanup")
    # This request's own 60 s assignment limiter runs the cleanup first.
    assert client.get("/api/v1/experiments/pricing_page/assignment").json()["recorded"] is False
    assert db.execute(text("SELECT count(*) FROM experiment_assignments")).scalar_one() == NEW_EXPOSURES_PER_IP


def test_non_running_experiments_spend_no_budget(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: 1_800_000_000.0))
    make_experiment(db, key="draft_one", variants=AB)
    for i in range(NEW_EXPOSURES_PER_IP + 1):
        client.cookies.set("sf_vid", f"draft-visitor-{i:08d}")
        client.get("/api/v1/experiments/draft_one/assignment")
    make_experiment(db, key="live_one", variants=AB, status="running", started_at=datetime.now(UTC))
    client.cookies.set("sf_vid", "live-visitor-00000000")
    assert client.get("/api/v1/experiments/live_one/assignment").json()["recorded"] is True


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


def test_admin_seed_pricing_page(admin: TestClient, db: Session) -> None:
    first = admin.post("/api/v1/admin/experiments/seed-pricing-page")
    assert first.status_code == 200
    body = first.json()
    assert (body["created"], body["started"]) == (True, True)
    x = body["experiment"]
    assert (x["key"], x["status"], x["control"]) == ("pricing_page", "running", "control")
    assert [(v["key"], v["weight"]) for v in x["variants"]] == [("control", 50), ("annual_first", 50)]

    second = admin.post("/api/v1/admin/experiments/seed-pricing-page").json()
    assert (second["created"], second["started"], second["experiment"]) == (False, False, x)
    actions = db.execute(
        text("SELECT action FROM audit_log WHERE entity_type = 'experiment' AND entity_id = :id ORDER BY id"),
        {"id": x["id"]},
    ).scalars()
    assert list(actions) == ["experiment.create", "experiment.start"]

    # The demo page can use it straight away.
    admin.cookies.set("sf_vid", VID)
    assigned = admin.get("/api/v1/experiments/pricing_page/assignment").json()
    assert assigned["recorded"] is True and assigned["variant"] in {"control", "annual_first"}


def test_admin_seed_pricing_page_starts_the_old_draft_preset(admin: TestClient) -> None:
    draft = admin.post("/api/v1/admin/experiments/presets/pricing-page").json()["experiment"]
    assert draft["status"] == "draft"
    seeded = admin.post("/api/v1/admin/experiments/seed-pricing-page").json()
    assert (seeded["created"], seeded["started"], seeded["experiment"]["id"]) == (False, True, draft["id"])


def test_admin_seed_pricing_page_requires_admin(client: TestClient, db: Session) -> None:
    assert client.post("/api/v1/admin/experiments/seed-pricing-page").status_code == 401
    login(client, db, make_user(db))
    assert client.post("/api/v1/admin/experiments/seed-pricing-page").status_code == 403
    assert db.execute(text("SELECT count(*) FROM experiments")).scalar_one() == 0


def test_admin_seed_pricing_page_needs_csrf_header(admin: TestClient) -> None:
    res = admin.post("/api/v1/admin/experiments/seed-pricing-page", headers={"X-Requested-With": ""})
    assert res.status_code == 403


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
    srm = body["sample_ratio"]  # 10 / 10 against 50 / 50: a clean split
    assert srm == {
        "expected_visitors": [10.0, 10.0],
        "chi_square": 0.0,
        "degrees_of_freedom": 1,
        "p_value": 1.0,
        "mismatch": False,
    }
    assert body["warnings"] == []


def test_admin_results_flag_a_sample_ratio_mismatch(admin: TestClient, db: Session) -> None:
    """Spoofed ids chosen to hash into control deflate its rate and make the treatment look
    like a winner; the results flag the split as broken."""
    now = datetime.now(UTC)
    exp = make_experiment(db, key="srm", variants=AB, status="running", started_at=now - timedelta(days=1))
    for i in range(80):
        make_assignment(db, exp, f"c{i}", "control", at=now - timedelta(hours=5))
    for i in range(20):
        make_assignment(db, exp, f"t{i}", "treatment", at=now - timedelta(hours=5))
    body = admin.get(f"/api/v1/admin/experiments/{exp}/results").json()
    srm = body["sample_ratio"]
    assert srm["expected_visitors"] == [50.0, 50.0]
    assert srm["chi_square"] == pytest.approx(36.0)  # 2 * 30^2 / 50
    assert srm["mismatch"] is True and srm["p_value"] < 0.001
    assert len(body["warnings"]) == 1 and "sample ratio mismatch" in body["warnings"][0]


def test_admin_results_sample_ratio_is_null_with_too_few_visitors(admin: TestClient, db: Session) -> None:
    now = datetime.now(UTC)
    exp = make_experiment(db, key="tiny", variants=AB, status="running", started_at=now - timedelta(days=1))
    make_assignment(db, exp, "c0", "control", at=now - timedelta(hours=5))
    body = admin.get(f"/api/v1/admin/experiments/{exp}/results").json()
    assert body["sample_ratio"] is None and body["warnings"] == []


def test_admin_results_not_found(admin: TestClient) -> None:
    assert admin.get("/api/v1/admin/experiments/999999/results").status_code == 404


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
        ("post", "/api/v1/admin/experiments/seed-pricing-page"): "adminSeedPricingPageExperiment",
    }
    for (method, path), op in ops.items():
        assert paths[path][method]["operationId"] == op
        assert paths[path][method]["tags"] == ["admin", "experiments"]


def test_openapi_seed_response_and_deprecated_preset(admin: TestClient) -> None:
    spec = admin.get("/api/v1/openapi.json").json()
    seed = spec["paths"]["/api/v1/admin/experiments/seed-pricing-page"]["post"]
    ref = seed["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/ExperimentSeed")
    assert set(spec["components"]["schemas"]["ExperimentSeed"]["required"]) == {"experiment", "created", "started"}
    assert spec["paths"]["/api/v1/admin/experiments/presets/pricing-page"]["post"]["deprecated"] is True
    results = spec["components"]["schemas"]["ExperimentResults"]
    assert {"sample_ratio", "warnings"} <= set(results["required"])
    assert set(spec["components"]["schemas"]["SampleRatio"]["required"]) == {
        "expected_visitors",
        "chi_square",
        "degrees_of_freedom",
        "p_value",
        "mismatch",
    }
    assignment = spec["components"]["schemas"]["Assignment"]
    assert "visitor_minted" in assignment["required"]
