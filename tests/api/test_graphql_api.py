"""GraphQL at /graphql: catalog queries, product, me (session cookie), paging, limits, errors."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from tests.factories import login, make_product, make_user
from tests.factories.platform import (
    add_image,
    add_price,
    gql,
    make_category,
    make_order,
    make_subscription,
    set_category,
)

PRODUCTS = """
query($category: String, $search: String, $first: Int, $after: String) {
  products(category: $category, search: $search, first: $first, after: $after) {
    nodes { id slug name category { slug name } prices { amountCents currency kind interval } images { url position } }
    pageInfo { endCursor hasNextPage }
  }
}
"""

ME = """
query($first: Int, $after: String) {
  me {
    email name
    orders(first: $first, after: $after) {
      nodes {
        number status totalCents currency itemCount
        items { productName quantity unitAmountCents lineTotalCents }
      }
      pageInfo { endCursor hasNextPage }
    }
    subscriptions { status productName amountCents currency interval cancelAtPeriodEnd }
  }
}
"""


def codes(body: dict[str, Any]) -> list[str]:
    return [e["extensions"]["code"] for e in body.get("errors", [])]


# ---------------------------------------------------------------- catalog


def test_categories_with_active_counts(client: TestClient, db: Session) -> None:
    cid, slug = make_category(db, name="Plugins", position=1)
    p1, _ = make_product(db)
    p2, _ = make_product(db, status="draft")
    set_category(db, p1, cid)
    set_category(db, p2, cid)
    body = gql(client, "{ categories { slug name productCount } }")
    assert "errors" not in body
    assert {"slug": slug, "name": "Plugins", "productCount": 1} in body["data"]["categories"]


def test_products_lists_active_with_prices_and_images(client: TestClient, db: Session) -> None:
    cid, slug = make_category(db)
    pid, _ = make_product(db, name="Alpha Tool", amount_cents=1999)
    add_price(db, pid, 900, interval="month")
    add_image(db, pid, 1)
    add_image(db, pid, 0)
    set_category(db, pid, cid)
    make_product(db, name="Alpha Draft", status="draft")
    body = gql(client, PRODUCTS, {"category": slug})
    assert "errors" not in body
    nodes = body["data"]["products"]["nodes"]
    assert [n["name"] for n in nodes] == ["Alpha Tool"]
    node = nodes[0]
    assert node["id"] == str(pid)
    assert node["category"]["slug"] == slug
    assert node["prices"] == [
        {"amountCents": 1999, "currency": "USD", "kind": "ONE_TIME", "interval": None},
        {"amountCents": 900, "currency": "USD", "kind": "RECURRING", "interval": "MONTH"},
    ]
    assert [i["position"] for i in node["images"]] == [0, 1]
    assert body["data"]["products"]["pageInfo"] == {"endCursor": None, "hasNextPage": False}


def test_products_keyset_pages_cover_everything_once(client: TestClient, db: Session) -> None:
    cid, slug = make_category(db)
    ids = []
    for i in range(5):
        pid, _ = make_product(db, name=f"Paged {i}")
        set_category(db, pid, cid)
        ids.append(str(pid))
    seen: list[str] = []
    after = None
    for _ in range(5):
        page = gql(client, PRODUCTS, {"category": slug, "first": 2, "after": after})["data"]["products"]
        seen += [n["id"] for n in page["nodes"]]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    assert seen == ids


def test_products_cursor_is_compatible_with_rest(client: TestClient, db: Session) -> None:
    cid, slug = make_category(db)
    for i in range(3):
        pid, _ = make_product(db, name=f"Shared {i}")
        set_category(db, pid, cid)
    rest = client.get("/api/v1/catalog/products", params={"category": slug, "limit": 1}).json()
    page = gql(client, PRODUCTS, {"category": slug, "first": 1, "after": rest["next_cursor"]})["data"]["products"]
    assert [n["name"] for n in page["nodes"]] == ["Shared 1"]


def test_products_search_ranks_like_rest(client: TestClient, db: Session) -> None:
    make_product(db, name="Stock Photo Pack")
    make_product(db, name="Photo Editor")
    make_product(db, name="Unrelated Thing")
    body = gql(client, PRODUCTS, {"search": "photo"})
    names = [n["name"] for n in body["data"]["products"]["nodes"]]
    assert names == ["Photo Editor", "Stock Photo Pack"]  # prefix match beats substring
    rest = client.get("/api/v1/catalog/products", params={"q": "photo"}).json()
    assert [p["name"] for p in rest["items"]] == names


def test_products_search_pages_by_rank(client: TestClient, db: Session) -> None:
    for name in ["Photo A", "Photo B", "My Photo C"]:
        make_product(db, name=name)
    first = gql(client, PRODUCTS, {"search": "photo", "first": 2})["data"]["products"]
    second = gql(client, PRODUCTS, {"search": "photo", "first": 2, "after": first["pageInfo"]["endCursor"]})
    names = [n["name"] for n in first["nodes"]] + [n["name"] for n in second["data"]["products"]["nodes"]]
    assert sorted(names) == ["My Photo C", "Photo A", "Photo B"]
    assert names[-1] == "My Photo C"


def test_products_unknown_category_is_an_error_with_code(client: TestClient, db: Session) -> None:
    body = gql(client, PRODUCTS, {"category": "no-such-category"})
    assert body["data"] is None
    assert codes(body) == ["category_not_found"]


@pytest.mark.parametrize("first", [0, 51, -1])
def test_page_size_is_bounded(client: TestClient, db: Session, first: int) -> None:
    body = gql(client, PRODUCTS, {"first": first})
    assert codes(body) == ["invalid_page_size"]
    assert body["errors"][0]["extensions"]["field"] == "first"


def test_bad_cursor_is_rejected(client: TestClient, db: Session) -> None:
    assert codes(gql(client, PRODUCTS, {"after": "not-a-cursor"})) == ["invalid_cursor"]
    # Well-formed base64 JSON of the wrong shape.
    from app.pagination import encode_cursor

    assert codes(gql(client, PRODUCTS, {"after": encode_cursor(1, 2, 3)})) == ["invalid_cursor"]


def test_product_by_slug(client: TestClient, db: Session) -> None:
    pid, _ = make_product(db, name="Detail Me")
    db.execute(text("UPDATE products SET description = 'Hello **world**' WHERE id = :p"), {"p": pid})
    add_image(db, pid, 0)
    slug = db.execute(text("SELECT slug FROM products WHERE id = :p"), {"p": pid}).scalar_one()
    body = gql(
        client, "query($s: String!) { product(slug: $s) { name description hasDownload images { url } } }", {"s": slug}
    )
    assert body["data"]["product"] == {
        "name": "Detail Me",
        "description": "Hello **world**",
        "hasDownload": False,
        "images": [{"url": f"https://img.example.com/{pid}/0.png"}],
    }


@pytest.mark.parametrize("status", ["draft", "archived"])
def test_product_hidden_unless_active(client: TestClient, db: Session, status: str) -> None:
    pid, _ = make_product(db, status=status)
    slug = db.execute(text("SELECT slug FROM products WHERE id = :p"), {"p": pid}).scalar_one()
    body = gql(client, "query($s: String!) { product(slug: $s) { name } }", {"s": slug})
    assert body == {"data": {"product": None}}


def test_inactive_prices_are_not_listed(client: TestClient, db: Session) -> None:
    pid, price_id = make_product(db, name="Price Change")
    add_price(db, pid, 2500)
    db.execute(text("UPDATE prices SET active = false WHERE id = :id"), {"id": price_id})
    slug = db.execute(text("SELECT slug FROM products WHERE id = :p"), {"p": pid}).scalar_one()
    body = gql(client, "query($s: String!) { product(slug: $s) { prices { amountCents } } }", {"s": slug})
    assert body["data"]["product"]["prices"] == [{"amountCents": 2500}]


# ---------------------------------------------------------------- me


def test_me_is_null_when_signed_out(client: TestClient, db: Session) -> None:
    assert gql(client, "{ me { email } }") == {"data": {"me": None}}


def test_me_with_a_bogus_cookie_is_null(client: TestClient, db: Session) -> None:
    client.cookies.set("sf_session", "not-a-real-token")
    assert gql(client, "{ me { email } }") == {"data": {"me": None}}


def test_me_orders_and_subscriptions(client: TestClient, db: Session) -> None:
    uid = make_user(db, email="gql@example.com", name="Graph Q")
    pid, _ = make_product(db, name="Thing")
    sub_product, _ = make_product(db, name="Monthly Plan")
    monthly = add_price(db, sub_product, 1200, interval="month")
    make_order(db, uid, [(pid, "Thing (old name)", 1500, 2)])
    make_order(db, uid, [(pid, "Thing", 1500, 1), (sub_product, "Monthly Plan", 1200, 1)], status="pending")
    make_subscription(db, uid, sub_product, monthly, status="active")
    login(client, db, uid)

    body = gql(client, ME)
    assert "errors" not in body
    me = body["data"]["me"]
    assert (me["email"], me["name"]) == ("gql@example.com", "Graph Q")
    orders = me["orders"]["nodes"]
    assert [o["status"] for o in orders] == ["PENDING", "PAID"]  # newest first
    assert orders[0]["totalCents"] == 2700 and orders[0]["itemCount"] == 2
    assert orders[1]["items"] == [
        {"productName": "Thing (old name)", "quantity": 2, "unitAmountCents": 1500, "lineTotalCents": 3000}
    ]
    assert me["subscriptions"] == [
        {
            "status": "ACTIVE",
            "productName": "Monthly Plan",
            "amountCents": 1200,
            "currency": "USD",
            "interval": "MONTH",
            "cancelAtPeriodEnd": False,
        }
    ]


def test_me_sees_only_own_orders(client: TestClient, db: Session) -> None:
    me_id = make_user(db)
    other = make_user(db)
    pid, _ = make_product(db)
    make_order(db, other, [(pid, "Theirs", 100, 1)])
    _, mine = make_order(db, me_id, [(pid, "Mine", 100, 1)])
    login(client, db, me_id)
    nodes = gql(client, ME)["data"]["me"]["orders"]["nodes"]
    assert [o["number"] for o in nodes] == [mine]
    assert gql(client, ME)["data"]["me"]["subscriptions"] == []


def test_me_orders_page(client: TestClient, db: Session) -> None:
    uid = make_user(db)
    pid, _ = make_product(db)
    numbers = [make_order(db, uid, [(pid, "X", 100, 1)])[1] for _ in range(5)]
    login(client, db, uid)
    seen: list[str] = []
    after = None
    while True:
        page = gql(client, ME, {"first": 2, "after": after})["data"]["me"]["orders"]
        seen += [o["number"] for o in page["nodes"]]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    assert seen == list(reversed(numbers))


def test_me_orders_bad_cursor(client: TestClient, db: Session) -> None:
    from app.pagination import encode_cursor

    uid = make_user(db)
    login(client, db, uid)
    body = gql(client, ME, {"after": encode_cursor("not a date", 1)})
    assert codes(body) == ["invalid_cursor"]


def test_subscriptions_live_first(client: TestClient, db: Session) -> None:
    from datetime import timedelta

    from tests.factories.platform import T0

    uid = make_user(db)
    p1, _ = make_product(db, name="Old Plan")
    p2, _ = make_product(db, name="Current Plan")
    old = add_price(db, p1, 500, interval="year")
    cur = add_price(db, p2, 700, interval="month")
    make_subscription(db, uid, p2, cur, status="active", start=T0 - timedelta(days=60))
    make_subscription(db, uid, p1, old, status="canceled", start=T0)
    login(client, db, uid)
    subs = gql(client, "{ me { subscriptions { productName status } } }")["data"]["me"]["subscriptions"]
    assert subs == [
        {"productName": "Current Plan", "status": "ACTIVE"},
        {"productName": "Old Plan", "status": "CANCELED"},
    ]


# ---------------------------------------------------------------- protocol and limits


def test_read_only_no_mutations(client: TestClient, db: Session) -> None:
    body = gql(client, "mutation { deleteEverything }")
    assert body["data"] is None
    assert codes(body) == ["invalid_query"]


def test_unknown_field_is_a_validation_error(client: TestClient, db: Session) -> None:
    body = gql(client, "{ products { nodes { passwordHash } } }")
    assert codes(body) == ["invalid_query"]


def test_alias_amplification_is_rejected(client: TestClient, db: Session) -> None:
    query = "{ " + " ".join(f"a{i}: products(first: 50) {{ nodes {{ id }} }}" for i in range(20)) + " }"
    body = gql(client, query)
    assert body["data"] is None
    assert codes(body) == ["invalid_query"]


def test_depth_limit() -> None:
    from app.graphql.schema import build_schema

    shallow = build_schema(max_depth=2)
    result = shallow.execute_sync("{ products { nodes { category { slug } } } }")
    assert result.errors and "exceeds maximum operation depth" in result.errors[0].message


def test_deepest_real_query_passes_default_limit(client: TestClient, db: Session) -> None:
    uid = make_user(db)
    login(client, db, uid)
    body = gql(client, ME)
    assert "errors" not in body


def test_operation_name_selects_operation(client: TestClient, db: Session) -> None:
    res = client.post(
        "/graphql",
        json={"query": "query A { me { email } } query B { categories { slug } }", "operationName": "B"},
    )
    assert res.json() == {"data": {"categories": []}}


def test_requires_json_content_type(client: TestClient, db: Session) -> None:
    res = client.post("/graphql", content='{"query": "{ me { email } }"}', headers={"Content-Type": "text/plain"})
    assert res.status_code in (415, 422)
    assert "data" not in res.json()


def test_form_post_is_refused(client: TestClient, db: Session) -> None:
    """A cross-site HTML form can only send form encodings; those never execute a query."""
    res = client.post("/graphql", data={"query": "{ me { email } }"})
    assert res.status_code in (415, 422)


def test_query_too_long_is_rejected(client: TestClient, db: Session) -> None:
    res = client.post("/graphql", json={"query": "{" + " " * 30_000 + "me { email } }"})
    assert res.status_code == 422


def test_unexpected_errors_are_masked(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import catalog as catalog_service

    def boom(_: Session) -> None:
        raise RuntimeError("secret internals")

    monkeypatch.setattr(catalog_service, "list_public_categories", boom)
    body = gql(client, "{ categories { slug } }")
    assert body["errors"][0]["message"] == "Internal server error"
    assert codes(body) == ["internal_error"]
    assert "secret" not in str(body)


def test_graphiql_served_outside_prod(client: TestClient) -> None:
    res = client.get("/graphql")
    assert res.status_code == 200
    assert "graphiql" in res.text.lower()


def test_graphiql_hidden_in_prod(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "env", "prod")
    assert client.get("/graphql").status_code == 404


def test_post_route_in_openapi(client: TestClient) -> None:
    spec = client.get("/api/v1/openapi.json").json()
    op = spec["paths"]["/graphql"]["post"]
    assert op["operationId"] == "queryGraphql"
    assert op["tags"] == ["graphql"]
    assert "get" not in spec["paths"]["/graphql"]
