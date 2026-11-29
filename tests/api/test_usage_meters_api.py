"""API: /admin/meters CRUD (tiers validated, key immutable, audited)."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import login, make_product, make_user
from tests.factories.usage import STANDARD_TIERS, add_event, make_meter

API = "/api/v1/admin/meters"


@pytest.fixture
def admin(client: TestClient, db: Session) -> int:
    uid = make_user(db, role="admin")
    login(client, db, uid)
    return uid


@pytest.fixture
def product(db: Session) -> int:
    return make_product(db, name="Acme API")[0]


def new_meter(product_id: int, **extra: Any) -> dict[str, Any]:
    return {
        "product_id": product_id,
        "key": "api.calls",
        "name": "API calls",
        "unit": "call",
        "aggregation": "sum",
        "tiers": list(reversed(STANDARD_TIERS)),  # any order: stored sorted
        **extra,
    }


def audit_actions(db: Session, meter_id: int) -> list[str]:
    return list(
        db.execute(
            text("SELECT action FROM audit_log WHERE entity_type = 'meter' AND entity_id = :id ORDER BY id"),
            {"id": meter_id},
        ).scalars()
    )


def test_customers_and_guests_are_refused(client: TestClient, db: Session) -> None:
    assert client.get(API).status_code == 401
    login(client, db, make_user(db))
    assert client.get(API).status_code == 403
    assert client.post(API, json={}).status_code == 403


def test_create_get_list(client: TestClient, db: Session, admin: int, product: int) -> None:
    res = client.post(API, json=new_meter(product))
    assert res.status_code == 201, res.text
    meter = res.json()
    assert meter["key"] == "api.calls"
    assert meter["product_name"] == "Acme API"
    assert meter["tiers"] == STANDARD_TIERS
    assert meter["active"] is True
    assert client.get(f"{API}/{meter['id']}").json() == meter
    assert [m["id"] for m in client.get(API).json()["items"]] == [meter["id"]]
    assert audit_actions(db, meter["id"]) == ["meter.create"]
    actor = db.execute(text("SELECT actor_id FROM audit_log WHERE entity_type = 'meter'")).scalar()
    assert actor == admin


def test_list_filters_and_paginates(client: TestClient, db: Session, admin: int, product: int) -> None:
    ids = [make_meter(db, key=f"meter.{i}", product_id=product, active=i % 2 == 0) for i in range(5)]
    page1 = client.get(API, params={"limit": 2}).json()
    page2 = client.get(API, params={"limit": 2, "after": page1["next_cursor"]}).json()
    page3 = client.get(API, params={"limit": 2, "after": page2["next_cursor"]}).json()
    assert [m["id"] for m in page1["items"] + page2["items"] + page3["items"]] == ids
    assert page3["next_cursor"] is None
    assert [m["id"] for m in client.get(API, params={"active": "false"}).json()["items"]] == [ids[1], ids[3]]
    assert client.get(API, params={"after": "garbage!"}).status_code == 400


def test_duplicate_key_is_409(client: TestClient, admin: int, product: int) -> None:
    assert client.post(API, json=new_meter(product)).status_code == 201
    res = client.post(API, json=new_meter(product))
    assert (res.status_code, res.json()["error"]["code"]) == (409, "meter_key_taken")


@pytest.mark.parametrize(
    ("tiers", "code"),
    [
        ([{"up_to": 100, "unit_cents": 1}], "tiers_not_open_ended"),
        (
            [{"up_to": 100, "unit_cents": 1}, {"up_to": 100, "unit_cents": 2}, {"up_to": None, "unit_cents": 1}],
            "tiers_not_ascending",
        ),
        ([{"up_to": None, "unit_cents": 1}, {"up_to": None, "unit_cents": 1}], "tiers_not_open_ended"),
        ([], "invalid_request"),
        ([{"up_to": None, "unit_cents": -1}], "invalid_request"),
        ([{"up_to": 0, "unit_cents": 1}, {"up_to": None, "unit_cents": 1}], "invalid_request"),
        ([{"up_to": None, "unit_cents": 0.5}], "invalid_request"),
    ],
)
def test_invalid_tiers_are_422(client: TestClient, admin: int, product: int, tiers: list[Any], code: str) -> None:
    res = client.post(API, json=new_meter(product, tiers=tiers))
    assert res.status_code == 422
    assert res.json()["error"]["code"] == code


@pytest.mark.parametrize(
    "bad",
    [{"key": "Upper.Case"}, {"aggregation": "avg"}, {"name": ""}, {"unknown": 1}],
)
def test_invalid_fields_are_422(client: TestClient, admin: int, product: int, bad: dict[str, Any]) -> None:
    assert client.post(API, json=new_meter(product, **bad)).status_code == 422


def test_unknown_product_is_422(client: TestClient, admin: int) -> None:
    res = client.post(API, json=new_meter(999_999_999))
    assert (res.status_code, res.json()["error"]["code"], res.json()["error"]["field"]) == (
        422,
        "product_not_found",
        "product_id",
    )


@pytest.fixture
def license_product(db: Session) -> int:
    return make_product(db, name="Acme Desktop", license=True)[0]


@pytest.fixture
def download_product(db: Session) -> int:
    product_id = make_product(db, name="Acme Installer")[0]
    db.execute(
        text("UPDATE products SET download_url = 'https://dl.example/acme.dmg' WHERE id = :id"), {"id": product_id}
    )
    return product_id


@pytest.mark.parametrize("which", ["license_product", "download_product"])
def test_product_that_delivers_something_is_not_meterable(
    client: TestClient, db: Session, admin: int, request: pytest.FixtureRequest, which: str
) -> None:
    """Paying a usage invoice fulfils its items' products: a product with license keys or a
    download would hand them out for paying a usage bill."""
    product_id = request.getfixturevalue(which)
    res = client.post(API, json=new_meter(product_id))
    assert res.status_code == 422
    assert (res.json()["error"]["code"], res.json()["error"]["field"]) == ("product_not_meterable", "product_id")
    assert db.execute(text("SELECT count(*) FROM meters")).scalar_one() == 0


@pytest.mark.parametrize("which", ["license_product", "download_product"])
def test_meter_cannot_be_moved_to_a_product_that_delivers_something(
    client: TestClient, db: Session, admin: int, product: int, request: pytest.FixtureRequest, which: str
) -> None:
    meter = client.post(API, json=new_meter(product)).json()
    res = client.patch(f"{API}/{meter['id']}", json={"product_id": request.getfixturevalue(which)})
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "product_not_meterable"
    assert client.get(f"{API}/{meter['id']}").json()["product_id"] == product
    assert audit_actions(db, meter["id"]) == ["meter.create"]


def test_update(client: TestClient, db: Session, admin: int, product: int) -> None:
    meter = client.post(API, json=new_meter(product)).json()
    res = client.patch(
        f"{API}/{meter['id']}",
        json={"name": "Requests", "aggregation": "count", "tiers": [{"up_to": None, "unit_cents": 3}], "active": False},
    )
    assert res.status_code == 200, res.text
    out = res.json()
    assert (out["name"], out["aggregation"], out["active"], out["unit"]) == ("Requests", "count", False, "call")
    assert out["tiers"] == [{"up_to": None, "unit_cents": 3}]
    assert audit_actions(db, meter["id"]) == ["meter.create", "meter.update"]
    before, after = db.execute(
        text("SELECT before, after FROM audit_log WHERE action = 'meter.update' AND entity_id = :id"),
        {"id": meter["id"]},
    ).one()
    assert (before["name"], after["name"]) == ("API calls", "Requests")


def test_key_is_immutable(client: TestClient, admin: int, product: int) -> None:
    meter = client.post(API, json=new_meter(product)).json()
    res = client.patch(f"{API}/{meter['id']}", json={"key": "other.key"})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "meter_key_immutable")
    assert client.patch(f"{API}/{meter['id']}", json={"key": "api.calls"}).status_code == 200  # unchanged is fine


def test_update_validates_tiers_and_product(client: TestClient, admin: int, product: int) -> None:
    meter = client.post(API, json=new_meter(product)).json()
    res = client.patch(f"{API}/{meter['id']}", json={"tiers": [{"up_to": 5, "unit_cents": 1}]})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "tiers_not_open_ended")
    res = client.patch(f"{API}/{meter['id']}", json={"product_id": 999_999_999})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "product_not_found")


def test_no_op_update_writes_no_audit_row(client: TestClient, db: Session, admin: int, product: int) -> None:
    meter = client.post(API, json=new_meter(product)).json()
    assert client.patch(f"{API}/{meter['id']}", json={}).status_code == 200
    assert audit_actions(db, meter["id"]) == ["meter.create"]


def test_unknown_meter_is_404(client: TestClient, admin: int) -> None:
    assert client.get(f"{API}/999999999").status_code == 404
    assert client.patch(f"{API}/999999999", json={"name": "x"}).status_code == 404
    assert client.delete(f"{API}/999999999").status_code == 404


def test_delete_unused_meter(client: TestClient, db: Session, admin: int, product: int) -> None:
    meter = client.post(API, json=new_meter(product)).json()
    assert client.delete(f"{API}/{meter['id']}").status_code == 204
    assert client.get(f"{API}/{meter['id']}").status_code == 404
    assert audit_actions(db, meter["id"]) == ["meter.create", "meter.delete"]


def test_meter_with_usage_cannot_be_deleted(client: TestClient, db: Session, admin: int, product: int) -> None:
    from datetime import UTC, datetime

    meter = client.post(API, json=new_meter(product)).json()
    add_event(db, make_user(db), meter["id"], 1, datetime.now(UTC))
    res = client.delete(f"{API}/{meter['id']}")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "meter_in_use")
