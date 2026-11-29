"""Admin product editor endpoints through the HTTP layer."""

import warnings
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.admin.products import router as admin_products_router
from app.api.catalog import discovery_finds_admin_package
from app.main import create_app
from app.plugins import import_submodules
from tests.factories import login, make_user
from tests.factories.catalog import (
    assign_key_to_new_order_item,
    audit_rows,
    make_catalog_product,
    make_category,
    make_image,
    make_price,
)

API = "/api/v1/admin"

# Every admin route, with path params filled in. Kept in sync with the OpenAPI schema below.
ADMIN_ROUTES = [
    ("GET", "/admin/products"),
    ("POST", "/admin/products"),
    ("GET", "/admin/products/1"),
    ("PATCH", "/admin/products/1"),
    ("POST", "/admin/products/1/prices"),
    ("POST", "/admin/prices/1/deactivate"),
    ("POST", "/admin/products/1/images"),
    ("DELETE", "/admin/products/1/images/1"),
    ("GET", "/admin/categories"),
    ("POST", "/admin/categories"),
    ("PATCH", "/admin/categories/1"),
    ("DELETE", "/admin/categories/1"),
    ("POST", "/admin/products/1/license-keys"),
    ("GET", "/admin/products/1/license-keys/stats"),
]


@pytest.fixture
def admin(client: TestClient, db: Session) -> int:
    user_id = make_user(db, role="admin")
    login(client, db, user_id)
    return user_id


# ---------------------------------------------------------------- access


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_admin_routes_are_403_for_customers(client: TestClient, db: Session, method: str, path: str) -> None:
    login(client, db, make_user(db))
    res = client.request(method, f"/api/v1{path}", json={})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "forbidden"


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_admin_routes_are_401_anonymous(client: TestClient, method: str, path: str) -> None:
    res = client.request(method, f"/api/v1{path}", json={})
    assert res.status_code == 401


def test_customer_cannot_change_anything(client: TestClient, db: Session) -> None:
    product_id = make_catalog_product(db, slug="cust-attempt", name="Original")
    login(client, db, make_user(db))
    assert client.patch(f"{API}/products/{product_id}", json={"name": "Hacked"}).status_code == 403
    name = db.execute(text("SELECT name FROM products WHERE id = :id"), {"id": product_id}).scalar_one()
    assert name == "Original"


def test_route_table_matches_openapi(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    admin_ops = [
        (method.upper(), path, op)
        for path, item in schema["paths"].items()
        if path.startswith("/api/v1/admin/products")
        or path.startswith("/api/v1/admin/prices")
        or path.startswith("/api/v1/admin/categories")
        for method, op in item.items()
    ]
    assert len(admin_ops) == len(ADMIN_ROUTES)
    for _, _, op in admin_ops:
        assert op["tags"] == ["admin"]
        assert op["operationId"][0].islower() and "_" not in op["operationId"]
    paths = {(m, p) for m, p, _ in admin_ops}
    # The API offers no way to edit a price: only create and deactivate.
    assert not any(p.startswith("/api/v1/admin/prices/{price_id}") and m in {"PUT", "PATCH"} for m, p in paths)
    assert ("POST", "/api/v1/admin/prices/{price_id}/deactivate") in paths


def _duplicate_operation_warnings(app: FastAPI) -> list[str]:
    app.openapi_schema = None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        app.openapi()
    return [str(w.message) for w in caught if "Duplicate Operation ID" in str(w.message)]


def test_every_route_is_mounted_exactly_once() -> None:
    # A route mounted twice (discovery plus the admin fallback) shows up as a duplicate
    # operation id when the schema is built; the paths dict in the schema would hide it.
    assert _duplicate_operation_warnings(create_app()) == []


def test_double_mount_detector_catches_a_double_mount() -> None:
    app = FastAPI()
    api = APIRouter(prefix="/api/v1")
    api.include_router(admin_products_router)
    api.include_router(admin_products_router)
    app.include_router(api)
    assert any("listAdminProducts" in w for w in _duplicate_operation_warnings(app))


@pytest.mark.parametrize(("with_init", "expected"), [(False, False), (True, True)])
def test_admin_fallback_follows_what_discovery_sees(tmp_path: Path, with_init: bool, expected: bool) -> None:
    (tmp_path / "admin").mkdir()
    (tmp_path / "admin" / "products.py").write_text("router = None\n")
    if with_init:
        # The foundation adding app/api/admin/__init__.py: discovery mounts it, the fallback stays off.
        (tmp_path / "admin" / "__init__.py").write_text("")
    assert discovery_finds_admin_package([str(tmp_path)]) is expected


def test_admin_fallback_matches_the_real_package() -> None:
    import app.api as api_pkg

    discovered = {m.__name__ for m in import_submodules("app.api")}
    assert discovery_finds_admin_package(api_pkg.__path__) == ("app.api.admin.products" in discovered)


# ---------------------------------------------------------------- products


def test_create_get_update_product(client: TestClient, db: Session, admin: int) -> None:
    cat = make_category(db, slug="admin-api-cat")
    res = client.post(
        f"{API}/products",
        json={"slug": "new-thing", "name": "New Thing", "description": "**bold**", "category_id": cat},
    )
    assert res.status_code == 201, res.text
    created = res.json()
    assert created["status"] == "draft"
    assert created["category"]["slug"] == "admin-api-cat"
    assert created["prices"] == [] and created["images"] == []

    got = client.get(f"{API}/products/{created['id']}").json()
    assert got == created

    res = client.patch(
        f"{API}/products/{created['id']}",
        json={
            "name": "Renamed",
            "slug": "renamed-thing",
            "status": "active",
            "delivers_license_key": True,
            "download_url": "https://dl.example/r",
            "category_id": None,
        },
    )
    assert res.status_code == 200, res.text
    updated = res.json()
    assert (updated["name"], updated["slug"], updated["status"]) == ("Renamed", "renamed-thing", "active")
    assert updated["delivers_license_key"] is True
    assert updated["download_url"] == "https://dl.example/r"
    assert updated["category"] is None

    (created_row,) = [r for r in audit_rows(db, "product.created") if r["entity_id"] == created["id"]]
    (updated_row,) = [r for r in audit_rows(db, "product.updated") if r["entity_id"] == created["id"]]
    assert created_row["actor_id"] == admin and updated_row["actor_id"] == admin
    assert updated_row["after"]["slug"] == "renamed-thing"


@pytest.mark.parametrize("slug", ["Bad Slug", "UPPER", "trailing-", "a--b", "", "under_score"])
def test_create_rejects_invalid_slug(client: TestClient, admin: int, slug: str) -> None:
    res = client.post(f"{API}/products", json={"slug": slug, "name": "X"})
    assert res.status_code == 422
    assert res.json()["error"]["field"] == "slug"


def test_slug_uniqueness_is_409(client: TestClient, db: Session, admin: int) -> None:
    make_catalog_product(db, slug="dupe-slug")
    other = make_catalog_product(db, slug="other-slug")
    res = client.post(f"{API}/products", json={"slug": "dupe-slug", "name": "X"})
    assert res.status_code == 409
    assert res.json()["error"] == {
        "code": "slug_taken",
        "message": "Another product already uses this slug",
        "field": "slug",
    }
    assert client.patch(f"{API}/products/{other}", json={"slug": "dupe-slug"}).status_code == 409
    assert not [r for r in audit_rows(db, "product.updated") if r["entity_id"] == other]


def test_update_validation(client: TestClient, db: Session, admin: int) -> None:
    pid = make_catalog_product(db)
    assert client.patch(f"{API}/products/{pid}", json={"name": None}).status_code == 422
    assert client.patch(f"{API}/products/{pid}", json={"status": "deleted"}).status_code == 422
    res = client.patch(f"{API}/products/{pid}", json={"category_id": 999_999_999})
    assert res.status_code == 422 and res.json()["error"]["code"] == "category_not_found"
    assert client.patch(f"{API}/products/999999999", json={"name": "x"}).status_code == 404


def test_admin_list_includes_all_statuses_and_searches(client: TestClient, db: Session, admin: int) -> None:
    cat = make_category(db, slug="admin-list-cat")
    a = make_catalog_product(db, name="Admin Listed Draft", status="draft", category_id=cat)
    b = make_catalog_product(db, name="Admin Listed Archived", status="archived", category_id=cat)
    make_price(db, b)
    make_price(db, b, active=False)
    res = client.get(f"{API}/products", params={"category": "admin-list-cat"})
    assert res.status_code == 200
    items = res.json()["items"]
    assert [i["id"] for i in items] == [b, a]
    assert items[0]["active_price_count"] == 1 and items[0]["status"] == "archived"
    found = client.get(f"{API}/products", params={"q": "listed draft"}).json()["items"]
    assert found[0]["id"] == a
    drafts = client.get(f"{API}/products", params={"status": "draft", "category": "admin-list-cat"}).json()
    assert [i["id"] for i in drafts["items"]] == [a]
    assert client.get(f"{API}/products", params={"status": "nope"}).status_code == 422


def test_get_missing_product(client: TestClient, admin: int) -> None:
    res = client.get(f"{API}/products/999999999")
    assert res.status_code == 404 and res.json()["error"]["code"] == "product_not_found"


# ---------------------------------------------------------------- prices


def test_create_and_deactivate_price(client: TestClient, db: Session, admin: int) -> None:
    pid = make_catalog_product(db, slug="priced")
    res = client.post(
        f"{API}/products/{pid}/prices",
        json={"amount_cents": 2900, "kind": "recurring", "interval": "year", "trial_days": 14},
    )
    assert res.status_code == 201, res.text
    price = res.json()
    assert price["amount_cents"] == 2900 and price["active"] is True and price["product_id"] == pid

    res = client.post(f"{API}/prices/{price['id']}/deactivate")
    assert res.status_code == 200 and res.json()["active"] is False
    assert client.post(f"{API}/prices/{price['id']}/deactivate").json()["active"] is False
    assert client.get("/api/v1/catalog/products/priced").json()["prices"] == []

    assert [r["actor_id"] for r in audit_rows(db, "price.created") if r["entity_id"] == price["id"]] == [admin]
    assert len([r for r in audit_rows(db, "price.deactivated") if r["entity_id"] == price["id"]]) == 1


def test_c9_price_has_no_update_route(client: TestClient, db: Session, admin: int) -> None:
    price_id = make_price(db, make_catalog_product(db), amount_cents=4900)
    for method in ("PUT", "PATCH"):
        res = client.request(method, f"{API}/prices/{price_id}", json={"amount_cents": 1})
        assert res.status_code in (404, 405)
    amount = db.execute(text("SELECT amount_cents FROM prices WHERE id = :id"), {"id": price_id}).scalar_one()
    assert amount == 4900


@pytest.mark.parametrize(
    "body",
    [
        {"amount_cents": 49.99, "kind": "one_time"},
        {"amount_cents": "4900", "kind": "one_time"},
        {"amount_cents": 100, "kind": "recurring"},
        {"amount_cents": 100, "kind": "one_time", "trial_days": 3},
        {"amount_cents": -5, "kind": "one_time"},
    ],
)
def test_create_price_validation(client: TestClient, db: Session, admin: int, body: dict[str, object]) -> None:
    pid = make_catalog_product(db)
    assert client.post(f"{API}/products/{pid}/prices", json=body).status_code == 422


def test_price_for_missing_product_and_missing_price(client: TestClient, admin: int) -> None:
    res = client.post(f"{API}/products/999999999/prices", json={"amount_cents": 1, "kind": "one_time"})
    assert res.status_code == 404
    assert client.post(f"{API}/prices/999999999/deactivate").status_code == 404


# ---------------------------------------------------------------- images


def test_add_and_delete_images(client: TestClient, db: Session, admin: int) -> None:
    pid = make_catalog_product(db)
    a = client.post(f"{API}/products/{pid}/images", json={"url": "https://i.example/a.png", "alt": "Front"})
    assert a.status_code == 201 and a.json()["position"] == 0
    b = client.post(f"{API}/products/{pid}/images", json={"url": "https://i.example/b.png", "position": 5})
    assert b.json()["position"] == 5
    clash = client.post(f"{API}/products/{pid}/images", json={"url": "https://i.example/c.png", "position": 5})
    assert clash.status_code == 409 and clash.json()["error"]["code"] == "image_position_taken"
    assert client.post(f"{API}/products/{pid}/images", json={"url": "not-a-url"}).status_code == 422

    res = client.delete(f"{API}/products/{pid}/images/{a.json()['id']}")
    assert res.status_code == 204 and res.content == b""
    assert client.delete(f"{API}/products/{pid}/images/{a.json()['id']}").status_code == 404
    images = client.get(f"{API}/products/{pid}").json()["images"]
    assert [i["id"] for i in images] == [b.json()["id"]]
    assert len([r for r in audit_rows(db, "product_image.added") if r["entity_id"] == pid]) == 2
    assert len([r for r in audit_rows(db, "product_image.removed") if r["entity_id"] == pid]) == 1


def test_delete_image_of_another_product_is_404(client: TestClient, db: Session, admin: int) -> None:
    a, b = make_catalog_product(db), make_catalog_product(db)
    image = make_image(db, a)
    assert client.delete(f"{API}/products/{b}/images/{image}").status_code == 404


# ---------------------------------------------------------------- categories


def test_category_crud(client: TestClient, db: Session, admin: int) -> None:
    res = client.post(f"{API}/categories", json={"slug": "api-crud", "name": "Crud", "position": 3})
    assert res.status_code == 201
    cat = res.json()
    assert cat["product_count"] == 0
    assert client.post(f"{API}/categories", json={"slug": "api-crud", "name": "Again"}).status_code == 409
    assert client.post(f"{API}/categories", json={"slug": "Bad Slug", "name": "X"}).status_code == 422

    pid = make_catalog_product(db, category_id=cat["id"], status="draft")
    listed = [c for c in client.get(f"{API}/categories").json() if c["id"] == cat["id"]]
    assert listed[0]["product_count"] == 1

    res = client.patch(f"{API}/categories/{cat['id']}", json={"name": "Renamed"})
    assert res.status_code == 200 and res.json()["name"] == "Renamed" and res.json()["slug"] == "api-crud"
    assert client.patch(f"{API}/categories/999999999", json={"name": "x"}).status_code == 404

    assert client.delete(f"{API}/categories/{cat['id']}").status_code == 204
    assert client.get(f"{API}/products/{pid}").json()["category"] is None
    assert client.delete(f"{API}/categories/{cat['id']}").status_code == 404
    for action in ("category.created", "category.updated", "category.deleted"):
        rows = [r for r in audit_rows(db, action) if r["entity_id"] == cat["id"]]
        assert [r["actor_id"] for r in rows] == [admin], action


# ---------------------------------------------------------------- license keys


def test_load_keys_as_json(client: TestClient, db: Session, admin: int) -> None:
    pid = make_catalog_product(db, license=True)
    res = client.post(f"{API}/products/{pid}/license-keys", json={"keys": ["J-1", "J-2", "J-1", "  "]})
    assert res.status_code == 200, res.text
    assert res.json() == {"received": 3, "inserted": 2, "duplicates": 1}
    res = client.post(f"{API}/products/{pid}/license-keys", json=["J-2", "J-3"])
    assert res.json() == {"received": 2, "inserted": 1, "duplicates": 1}
    stats = client.get(f"{API}/products/{pid}/license-keys/stats").json()
    assert stats == {"product_id": pid, "free": 3, "assigned": 0, "revoked": 0, "total": 3}
    rows = [r for r in audit_rows(db, "license_keys.loaded") if r["entity_id"] == pid]
    assert [r["actor_id"] for r in rows] == [admin, admin]


def test_load_keys_as_csv(client: TestClient, db: Session, admin: int) -> None:
    pid = make_catalog_product(db, license=True)
    body = "key,batch\nCSV-1,a\nCSV-2,a\nCSV-1,b\n\n"
    res = client.post(f"{API}/products/{pid}/license-keys", content=body, headers={"Content-Type": "text/csv"})
    assert res.status_code == 200, res.text
    assert res.json() == {"received": 3, "inserted": 2, "duplicates": 1}


def test_load_keys_never_reassigns(client: TestClient, db: Session, admin: int) -> None:
    a = make_catalog_product(db, license=True)
    b = make_catalog_product(db, license=True)
    client.post(f"{API}/products/{a}/license-keys", json={"keys": ["RE-1"]})
    item_id = assign_key_to_new_order_item(db, "RE-1")
    res = client.post(f"{API}/products/{b}/license-keys", json={"keys": ["RE-1"]})
    assert res.json() == {"received": 1, "inserted": 0, "duplicates": 1}
    row = db.execute(text("SELECT product_id, order_item_id FROM license_keys WHERE key = 'RE-1'")).one()
    assert (row.product_id, row.order_item_id) == (a, item_id)
    assert client.get(f"{API}/products/{a}/license-keys/stats").json()["assigned"] == 1
    assert client.get(f"{API}/products/{b}/license-keys/stats").json()["total"] == 0


@pytest.mark.parametrize(
    ("content", "content_type", "status", "code"),
    [
        ('{"keys": "not-a-list"}', "application/json", 422, "invalid_request"),
        ("{not json", "application/json", 422, "invalid_request"),
        ('{"keys": ["has space"]}', "application/json", 400, "invalid_license_key"),
        ("<keys/>", "application/xml", 415, "unsupported_media_type"),
        ("A" * 200_000, "text/csv", 422, "invalid_request"),
    ],
)
def test_load_keys_bad_bodies(
    client: TestClient, db: Session, admin: int, content: str, content_type: str, status: int, code: str
) -> None:
    pid = make_catalog_product(db, license=True)
    res = client.post(f"{API}/products/{pid}/license-keys", content=content, headers={"Content-Type": content_type})
    assert res.status_code == status, res.text
    assert res.json()["error"]["code"] == code
    assert client.get(f"{API}/products/{pid}/license-keys/stats").json()["total"] == 0


def test_load_keys_for_product_without_keys_or_missing(client: TestClient, db: Session, admin: int) -> None:
    pid = make_catalog_product(db, license=False)
    res = client.post(f"{API}/products/{pid}/license-keys", json={"keys": ["X-1"]})
    assert res.status_code == 409 and res.json()["error"]["code"] == "license_keys_not_enabled"
    assert client.post(f"{API}/products/999999999/license-keys", json={"keys": ["X"]}).status_code == 404
    assert client.get(f"{API}/products/999999999/license-keys/stats").status_code == 404


def test_license_key_route_documents_both_body_types(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    op = schema["paths"]["/api/v1/admin/products/{product_id}/license-keys"]["post"]
    assert set(op["requestBody"]["content"]) == {"application/json", "text/csv"}
