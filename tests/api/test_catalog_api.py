"""Public catalog endpoints through the HTTP layer."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.factories.catalog import make_catalog_product, make_category, make_image, make_price

API = "/api/v1/catalog"


def test_list_categories_with_active_counts(client: TestClient, db: Session) -> None:
    cat = make_category(db, slug="api-cat", name="API Cat", position=0)
    make_catalog_product(db, category_id=cat)
    make_catalog_product(db, category_id=cat, status="draft")
    res = client.get(f"{API}/categories")
    assert res.status_code == 200
    (row,) = [c for c in res.json() if c["slug"] == "api-cat"]
    assert row == {"id": cat, "slug": "api-cat", "name": "API Cat", "position": 0, "product_count": 1}


def test_list_products_shape(client: TestClient, db: Session) -> None:
    cat = make_category(db, slug="shape-cat", name="Shape")
    pid = make_catalog_product(db, slug="shape-prod", name="Shape Product", category_id=cat, license=True)
    price = make_price(db, pid, amount_cents=900, kind="recurring", interval="month", trial_days=14)
    make_image(db, pid, position=0, url="https://img.example/shape.png")
    res = client.get(f"{API}/products", params={"category": "shape-cat"})
    assert res.status_code == 200
    body = res.json()
    assert body["next_cursor"] is None
    (item,) = body["items"]
    assert item["slug"] == "shape-prod"
    assert item["category"] == {"id": cat, "slug": "shape-cat", "name": "Shape"}
    assert item["delivers_license_key"] is True
    assert item["image"]["url"] == "https://img.example/shape.png"
    assert item["prices"] == [
        {
            "id": price,
            "amount_cents": 900,
            "currency": "USD",
            "kind": "recurring",
            "interval": "month",
            "interval_count": 1,
            "trial_days": 14,
        }
    ]
    assert isinstance(item["prices"][0]["amount_cents"], int)


def test_list_products_hides_drafts_and_paginates(client: TestClient, db: Session) -> None:
    cat = make_category(db, slug="page-cat")
    for i in range(5):
        make_catalog_product(db, name=f"Paged {i}", category_id=cat)
    make_catalog_product(db, name="Paged Draft", category_id=cat, status="draft")
    first = client.get(f"{API}/products", params={"category": "page-cat", "limit": 3}).json()
    assert [p["name"] for p in first["items"]] == ["Paged 0", "Paged 1", "Paged 2"]
    second = client.get(f"{API}/products", params={"category": "page-cat", "limit": 3, "after": first["next_cursor"]})
    assert [p["name"] for p in second.json()["items"]] == ["Paged 3", "Paged 4"]
    assert second.json()["next_cursor"] is None


def test_search(client: TestClient, db: Session) -> None:
    make_catalog_product(db, slug="srch-1", name="Markdown Editor Pro")
    make_catalog_product(db, slug="srch-2", name="Markdown Editor Draft", status="draft")
    res = client.get(f"{API}/products", params={"q": "markdwn editor"})
    assert res.status_code == 200
    assert [p["slug"] for p in res.json()["items"]] == ["srch-1"]


def test_unknown_category_is_404(client: TestClient) -> None:
    res = client.get(f"{API}/products", params={"category": "nope-nope"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "category_not_found"


def test_bad_cursor_and_limit(client: TestClient) -> None:
    res = client.get(f"{API}/products", params={"after": "garbage!!"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["field"]) == ("invalid_cursor", "after")
    assert client.get(f"{API}/products", params={"limit": 0}).status_code == 422
    assert client.get(f"{API}/products", params={"limit": 101}).status_code == 422


def test_product_detail(client: TestClient, db: Session) -> None:
    pid = make_catalog_product(
        db, slug="detail-prod", name="Detail", description="# Title\n\nBody", download_url="https://dl.example/d"
    )
    make_price(db, pid, amount_cents=4900)
    make_price(db, pid, amount_cents=100, active=False)
    make_image(db, pid, position=2)
    make_image(db, pid, position=1)
    res = client.get(f"{API}/products/detail-prod")
    assert res.status_code == 200
    body = res.json()
    assert body["description"] == "# Title\n\nBody"
    assert body["has_download"] is True
    assert "download_url" not in body  # the link is for buyers only
    assert [i["position"] for i in body["images"]] == [1, 2]
    assert [p["amount_cents"] for p in body["prices"]] == [4900]


def test_draft_and_archived_products_are_404(client: TestClient, db: Session) -> None:
    make_catalog_product(db, slug="hidden-draft", status="draft")
    make_catalog_product(db, slug="hidden-archived", status="archived")
    for slug in ("hidden-draft", "hidden-archived", "never-existed"):
        res = client.get(f"{API}/products/{slug}")
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "product_not_found"


def test_catalog_routes_are_in_openapi_with_ids_and_tags(client: TestClient) -> None:
    schema = client.get("/api/v1/openapi.json").json()
    ops = {
        (method, path): op
        for path, item in schema["paths"].items()
        if path.startswith("/api/v1/catalog")
        for method, op in item.items()
    }
    assert {op["operationId"] for op in ops.values()} == {"listCategories", "listProducts", "getProduct"}
    assert all(op["tags"] == ["catalog"] for op in ops.values())
