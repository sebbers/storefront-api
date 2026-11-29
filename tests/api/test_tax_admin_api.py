"""Admin tax console through HTTP: rates CRUD, lookup cache, report, access, audit, OpenAPI."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock, get_clock
from tests.factories import login, make_user
from tests.factories.catalog import audit_rows
from tests.factories.tax import FRESNO, LA, SF, Line, make_lookup, make_order, make_rate

API = "/api/v1/admin/tax"
NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)

ROUTES = [
    ("GET", "/admin/tax/rates"),
    ("POST", "/admin/tax/rates"),
    ("GET", "/admin/tax/rates/1"),
    ("PATCH", "/admin/tax/rates/1"),
    ("DELETE", "/admin/tax/rates/1"),
    ("GET", "/admin/tax/lookups"),
    ("DELETE", "/admin/tax/lookups/1"),
    ("GET", "/admin/tax/report?from=2026-01-01&to=2026-01-31"),
]


@pytest.fixture
def admin(client: TestClient, db: Session) -> int:
    user_id = make_user(db, role="admin")
    login(client, db, user_id)
    client.app.dependency_overrides[get_clock] = lambda: FrozenClock(NOW)  # type: ignore[attr-defined]
    return user_id


def new_rate(**overrides: Any) -> dict[str, Any]:
    return {
        "country": "US",
        "region": "CA",
        "jurisdiction": "California",
        "rate_bps": 725,
        "effective_from": "2026-01-01",
        "effective_to": None,
        **overrides,
    }


# ---------------------------------------------------------------- access


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_tax_routes_are_401_anonymous(client: TestClient, method: str, path: str) -> None:
    assert client.request(method, f"/api/v1{path}", json={}).status_code == 401


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_tax_routes_are_403_for_customers(client: TestClient, db: Session, method: str, path: str) -> None:
    login(client, db, make_user(db))
    res = client.request(method, f"/api/v1{path}", json={})
    assert res.status_code == 403 and res.json()["error"]["code"] == "forbidden"


def test_openapi_operations(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    ops = {
        (method.upper(), path): op
        for path, item in paths.items()
        if path.startswith("/api/v1/admin/tax")
        for method, op in item.items()
    }
    assert {k: v["operationId"] for k, v in ops.items()} == {
        ("GET", "/api/v1/admin/tax/rates"): "listTaxRates",
        ("POST", "/api/v1/admin/tax/rates"): "createTaxRate",
        ("GET", "/api/v1/admin/tax/rates/{rate_id}"): "getTaxRate",
        ("PATCH", "/api/v1/admin/tax/rates/{rate_id}"): "updateTaxRate",
        ("DELETE", "/api/v1/admin/tax/rates/{rate_id}"): "deleteTaxRate",
        ("GET", "/api/v1/admin/tax/lookups"): "listTaxLookups",
        ("DELETE", "/api/v1/admin/tax/lookups/{lookup_id}"): "deleteTaxLookup",
        ("GET", "/api/v1/admin/tax/report"): "getTaxReport",
    }
    assert all(op["tags"] == ["admin", "tax"] for op in ops.values())
    assert "409" in ops[("POST", "/api/v1/admin/tax/rates")]["responses"]
    assert "409" in ops[("PATCH", "/api/v1/admin/tax/rates/{rate_id}")]["responses"]
    report_params = {p["name"] for p in ops[("GET", "/api/v1/admin/tax/report")]["parameters"]}
    assert report_params == {"from", "to"}


# ---------------------------------------------------------------- rates


def test_create_rate(client: TestClient, db: Session, admin: int) -> None:
    res = client.post(
        f"{API}/rates", json=new_rate(region="ca", country="us", postal_code="94102-1234", jurisdiction=" SF ")
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert {k: body[k] for k in ("country", "region", "jurisdiction", "postal_code", "rate_bps")} == {
        "country": "US",
        "region": "CA",
        "jurisdiction": "SF",
        "postal_code": "94102",
        "rate_bps": 725,
    }
    assert (body["effective_from"], body["effective_to"]) == ("2026-01-01", None)
    [row] = audit_rows(db, "tax_rate.created")
    assert row["actor_id"] == admin and row["entity_id"] == body["id"]
    assert row["after"]["rate_bps"] == 725 and row["after"]["postal_code"] == "94102"


@pytest.mark.parametrize(
    "patch",
    [
        {"rate_bps": -1},
        {"rate_bps": 3001},
        {"rate_bps": 7.25},
        {"country": "USA"},
        {"jurisdiction": ""},
        {"region": ""},
        {"effective_from": "not-a-date"},
        {"effective_from": "2026-02-01", "effective_to": "2026-02-01"},
        {"effective_from": "2026-02-01", "effective_to": "2026-01-01"},
    ],
)
def test_create_rate_validation(client: TestClient, admin: int, patch: dict[str, Any]) -> None:
    res = client.post(f"{API}/rates", json=new_rate(**patch))
    assert res.status_code == 422, res.text
    assert res.json()["error"]["code"] == "invalid_request"


def test_c10_api_rejects_overlap_with_409_and_allows_adjacent(client: TestClient, db: Session, admin: int) -> None:
    first = client.post(f"{API}/rates", json=new_rate(effective_from="2026-01-01", effective_to="2026-07-01"))
    assert first.status_code == 201

    overlap = client.post(f"{API}/rates", json=new_rate(effective_from="2026-06-30", rate_bps=750))
    assert overlap.status_code == 409
    assert overlap.json()["error"]["code"] == "tax_rate_overlap"

    adjacent = client.post(f"{API}/rates", json=new_rate(effective_from="2026-07-01", rate_bps=750))
    assert adjacent.status_code == 201, adjacent.text

    stretch = client.patch(f"{API}/rates/{first.json()['id']}", json={"effective_to": "2026-07-02"})
    assert stretch.status_code == 409 and stretch.json()["error"]["code"] == "tax_rate_overlap"

    assert len(audit_rows(db, "tax_rate.created")) == 2
    assert audit_rows(db, "tax_rate.updated") == []


def test_c10_one_jurisdiction_name_holds_one_zip_per_period(client: TestClient, admin: int) -> None:
    # Known schema limit: postal_code is not part of the C10 exclusion, so a second ZIP under the
    # same jurisdiction name and dates overlaps. The 409 says so and how to model it instead.
    sf = new_rate(jurisdiction="San Francisco", postal_code="94102", rate_bps=862)
    assert client.post(f"{API}/rates", json=sf).status_code == 201
    second_zip = client.post(f"{API}/rates", json={**sf, "postal_code": "94103"})
    assert second_zip.status_code == 409
    error = second_zip.json()["error"]
    assert error["code"] == "tax_rate_overlap" and "ZIP" in error["message"]
    own_name = client.post(f"{API}/rates", json={**sf, "postal_code": "94103", "jurisdiction": "San Francisco 94103"})
    assert own_name.status_code == 201, own_name.text


def test_create_rate_maps_a_full_state_name_to_its_code(client: TestClient, admin: int) -> None:
    res = client.post(f"{API}/rates", json=new_rate(region="California"))
    assert res.status_code == 201, res.text
    assert res.json()["region"] == "CA"


def test_get_rate_and_404(client: TestClient, db: Session, admin: int) -> None:
    rate_id = make_rate(db, jurisdiction="California", start=date(2026, 1, 1), end=date(2026, 7, 1))
    res = client.get(f"{API}/rates/{rate_id}")
    assert res.status_code == 200
    assert (res.json()["effective_from"], res.json()["effective_to"]) == ("2026-01-01", "2026-07-01")
    missing = client.get(f"{API}/rates/999999")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "tax_rate_not_found"


def test_update_rate(client: TestClient, db: Session, admin: int) -> None:
    rate_id = make_rate(db, jurisdiction="California", rate_bps=725, start=date(2026, 1, 1))
    res = client.patch(f"{API}/rates/{rate_id}", json={"rate_bps": 750, "effective_to": "2027-01-01"})
    assert res.status_code == 200, res.text
    assert (res.json()["rate_bps"], res.json()["effective_to"], res.json()["jurisdiction"]) == (
        750,
        "2027-01-01",
        "California",
    )
    [row] = audit_rows(db, "tax_rate.updated")
    assert row["actor_id"] == admin
    assert (row["before"]["rate_bps"], row["after"]["rate_bps"]) == (725, 750)
    assert (row["before"]["effective_to"], row["after"]["effective_to"]) == (None, "2027-01-01")

    # effective_to: null reopens the range; postal_code: null clears it.
    res = client.patch(f"{API}/rates/{rate_id}", json={"effective_to": None, "postal_code": None})
    assert res.status_code == 200 and res.json()["effective_to"] is None


def test_update_rate_noop_writes_no_audit(client: TestClient, db: Session, admin: int) -> None:
    rate_id = make_rate(db, rate_bps=725, start=date(2026, 1, 1))
    assert client.patch(f"{API}/rates/{rate_id}", json={"rate_bps": 725}).status_code == 200
    assert audit_rows(db, "tax_rate.updated") == []


@pytest.mark.parametrize(
    "patch",
    [
        {"rate_bps": None},
        {"jurisdiction": None},
        {"effective_from": None},
        {"effective_to": "2025-12-31"},
        {"effective_to": "2026-01-01"},
        {"rate_bps": 5000},
    ],
)
def test_update_rate_validation(client: TestClient, db: Session, admin: int, patch: dict[str, Any]) -> None:
    rate_id = make_rate(db, start=date(2026, 1, 1))
    res = client.patch(f"{API}/rates/{rate_id}", json=patch)
    assert res.status_code == 422, res.text


def test_update_missing_rate_is_404(client: TestClient, admin: int) -> None:
    assert client.patch(f"{API}/rates/999999", json={"rate_bps": 1}).status_code == 404


def test_delete_rate(client: TestClient, db: Session, admin: int) -> None:
    rate_id = make_rate(db, jurisdiction="California", rate_bps=725)
    res = client.delete(f"{API}/rates/{rate_id}")
    assert res.status_code == 204 and res.content == b""
    assert db.execute(text("SELECT count(*) FROM tax_rates WHERE id = :id"), {"id": rate_id}).scalar_one() == 0
    [row] = audit_rows(db, "tax_rate.deleted")
    assert row["entity_id"] == rate_id and row["before"]["jurisdiction"] == "California"
    assert client.delete(f"{API}/rates/{rate_id}").status_code == 404


def test_list_rates_filters_and_pages(client: TestClient, db: Session, admin: int) -> None:
    make_rate(db, jurisdiction="California", end=date(2026, 7, 1))
    make_rate(db, jurisdiction="California", rate_bps=750, start=date(2026, 7, 1))
    make_rate(db, jurisdiction="San Francisco", postal_code="94102")
    make_rate(db, jurisdiction="Los Angeles", postal_code="90012")
    make_rate(db, jurisdiction="Nevada", region="NV")

    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2, "country": "US"}
        if cursor:
            params["after"] = cursor
        res = client.get(f"{API}/rates", params=params)
        assert res.status_code == 200
        page = res.json()
        assert len(page["items"]) <= 2
        seen += [f"{i['region']}/{i['jurisdiction']}" for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == [
        "CA/California",
        "CA/California",
        "CA/Los Angeles",
        "CA/San Francisco",
        "NV/Nevada",
    ]

    ca = client.get(f"{API}/rates", params={"region": "ca"}).json()["items"]
    assert len(ca) == 4
    on_day = client.get(f"{API}/rates", params={"jurisdiction": "California", "active_on": "2026-07-01"}).json()
    assert [i["rate_bps"] for i in on_day["items"]] == [750]


def test_list_rates_bad_cursor(client: TestClient, admin: int) -> None:
    res = client.get(f"{API}/rates", params={"after": "garbage"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_cursor"


# ---------------------------------------------------------------- lookups


def test_list_lookups_newest_first_with_expiry(client: TestClient, db: Session, admin: int) -> None:
    old = make_lookup(db, SF, jurisdiction="SF", fetched_at=NOW - timedelta(days=40))
    mid = make_lookup(db, LA, jurisdiction="LA", fetched_at=NOW - timedelta(days=10))
    new = make_lookup(db, FRESNO, jurisdiction="Fresno", source="service", fetched_at=NOW - timedelta(hours=1))

    first = client.get(f"{API}/lookups", params={"limit": 2})
    assert first.status_code == 200
    body = first.json()
    assert [i["id"] for i in body["items"]] == [new, mid]
    assert body["items"][0]["expired"] is False
    assert len(body["items"][0]["address_hash"]) == 64
    second = client.get(f"{API}/lookups", params={"limit": 2, "after": body["next_cursor"]}).json()
    assert [i["id"] for i in second["items"]] == [old] and second["next_cursor"] is None
    item = second["items"][0]
    assert item["expired"] is True
    assert datetime.fromisoformat(item["expires_at"]) == NOW - timedelta(days=10)

    only_la = client.get(f"{API}/lookups", params={"jurisdiction": "LA"}).json()["items"]
    assert [i["id"] for i in only_la] == [mid]


def test_list_lookups_bad_cursor(client: TestClient, admin: int) -> None:
    from app.pagination import encode_cursor

    for cursor in ("garbage", encode_cursor("not-a-date", 1), encode_cursor("2026-01-01T00:00:00", 1)):
        res = client.get(f"{API}/lookups", params={"after": cursor})
        assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_cursor"


def test_delete_lookup(client: TestClient, db: Session, admin: int) -> None:
    lookup_id = make_lookup(db, SF, jurisdiction="SF", fetched_at=NOW)
    assert client.delete(f"{API}/lookups/{lookup_id}").status_code == 204
    assert db.execute(text("SELECT count(*) FROM tax_lookups")).scalar_one() == 0
    [row] = audit_rows(db, "tax_lookup.deleted")
    assert row["actor_id"] == admin and row["before"]["jurisdiction"] == "SF"
    res = client.delete(f"{API}/lookups/{lookup_id}")
    assert res.status_code == 404 and res.json()["error"]["code"] == "tax_lookup_not_found"


# ---------------------------------------------------------------- report


def test_report_api(client: TestClient, db: Session, admin: int) -> None:
    make_order(db, [Line(10000, tax_cents=725)], paid_at=datetime(2026, 3, 5, tzinfo=UTC))
    res = client.get(f"{API}/report", params={"from": "2026-03-01", "to": "2026-03-31"})
    assert res.status_code == 200, res.text
    assert res.json() == {
        "from_date": "2026-03-01",
        "to_date": "2026-03-31",
        "rows": [
            {
                "month": "2026-03-01",
                "jurisdiction": "California",
                "currency": "USD",
                "order_count": 1,
                "taxable_cents": 10000,
                "tax_cents": 725,
                "refunded_tax_cents": 0,
                "net_tax_cents": 725,
            }
        ],
    }


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({"from": "2026-03-31", "to": "2026-03-01"}, 422),
        ({"from": "2010-01-01", "to": "2026-01-01"}, 422),
        ({"from": "2026-03-01"}, 422),
        ({"from": "nope", "to": "2026-03-01"}, 422),
    ],
)
def test_report_api_validation(client: TestClient, admin: int, params: dict[str, str], status: int) -> None:
    res = client.get(f"{API}/report", params=params)
    assert res.status_code == status and res.json()["error"]["code"] == "invalid_request"
