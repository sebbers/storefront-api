"""N+1 guard: listing products with prices and images, or orders with items, costs a fixed
number of queries however many rows the page holds."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.factories import login, make_product, make_user
from tests.factories.platform import add_image, add_price, count_queries, gql, make_category, make_order, set_category

PRODUCTS = """
query($c: String) {
  products(category: $c, first: 50) {
    nodes { slug prices { amountCents } images { url } category { slug } }
  }
}
"""
ORDERS = "{ me { orders(first: 50) { nodes { number items { productName } } } } }"


def _catalog(db: Session, n: int) -> str:
    cid, slug = make_category(db)
    for _ in range(n):
        pid, _ = make_product(db)
        add_price(db, pid, 900, interval="month")
        add_image(db, pid, 0)
        add_image(db, pid, 1)
        set_category(db, pid, cid)
    return slug


def test_graphql_products_with_prices_and_images_is_not_n_plus_one(client: TestClient, db: Session) -> None:
    small, large = _catalog(db, 2), _catalog(db, 40)

    with count_queries(db) as few:
        body = gql(client, PRODUCTS, {"c": small})
    assert len(body["data"]["products"]["nodes"]) == 2
    with count_queries(db) as many:
        body = gql(client, PRODUCTS, {"c": large})
    nodes = body["data"]["products"]["nodes"]
    assert len(nodes) == 40
    assert all(len(n["prices"]) == 2 and len(n["images"]) == 2 for n in nodes)

    assert many.count == few.count
    assert len(many.selects("prices")) == 1
    assert len(many.selects("product_images")) == 1
    assert many.count <= 4  # category check, product page, prices batch, images batch


def test_graphql_fields_not_asked_for_are_not_loaded(client: TestClient, db: Session) -> None:
    slug = _catalog(db, 5)
    with count_queries(db) as log:
        gql(client, "query($c: String) { products(category: $c) { nodes { slug } } }", {"c": slug})
    assert log.selects("prices") == []
    assert log.selects("product_images") == []


def test_graphql_orders_with_items_is_not_n_plus_one(client: TestClient, db: Session) -> None:
    pid, _ = make_product(db)
    few_user, many_user = make_user(db), make_user(db)
    for _ in range(2):
        make_order(db, few_user, [(pid, "A", 100, 1), (pid, "B", 200, 1)])
    for _ in range(30):
        make_order(db, many_user, [(pid, "A", 100, 1), (pid, "B", 200, 1)])

    login(client, db, few_user)
    with count_queries(db) as few:
        gql(client, ORDERS)
    login(client, db, many_user)
    with count_queries(db) as many:
        body = gql(client, ORDERS)
    orders = body["data"]["me"]["orders"]["nodes"]
    assert len(orders) == 30 and all(len(o["items"]) == 2 for o in orders)
    assert many.count == few.count
    assert many.count <= 4  # session lookup (+ last_seen touch), orders page, items batch
