"""Catalog factories: categories, products with chosen slugs/names, prices, images, key pools."""

from itertools import count

from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import make_user

_seq = count(1)


def make_category(db: Session, *, slug: str | None = None, name: str | None = None, position: int = 0) -> int:
    n = next(_seq)
    return int(
        db.execute(
            text("INSERT INTO categories (slug, name, position) VALUES (:s, :n, :p) RETURNING id"),
            {"s": slug or f"cat-{n}", "n": name or f"Category {n}", "p": position},
        ).scalar_one()
    )


def make_catalog_product(
    db: Session,
    *,
    slug: str | None = None,
    name: str | None = None,
    status: str = "active",
    category_id: int | None = None,
    license: bool = False,
    description: str = "",
    download_url: str | None = None,
) -> int:
    n = next(_seq)
    return int(
        db.execute(
            text(
                "INSERT INTO products (slug, name, status, category_id, delivers_license_key, description,"
                " download_url) VALUES (:slug, :name, :status, :cat, :lic, :d, :dl) RETURNING id"
            ),
            {
                "slug": slug or f"cat-product-{n}",
                "name": name or f"Catalog Product {n}",
                "status": status,
                "cat": category_id,
                "lic": license,
                "d": description,
                "dl": download_url,
            },
        ).scalar_one()
    )


def make_price(
    db: Session,
    product_id: int,
    *,
    amount_cents: int = 1000,
    kind: str = "one_time",
    interval: str | None = None,
    trial_days: int = 0,
    active: bool = True,
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO prices (product_id, amount_cents, kind, interval, trial_days, active)"
                " VALUES (:pid, :amt, :kind, :interval, :trial, :active) RETURNING id"
            ),
            {
                "pid": product_id,
                "amt": amount_cents,
                "kind": kind,
                "interval": interval,
                "trial": trial_days,
                "active": active,
            },
        ).scalar_one()
    )


def make_image(db: Session, product_id: int, *, position: int = 0, url: str | None = None) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO product_images (product_id, url, alt, position) VALUES (:pid, :url, 'alt', :pos)"
                " RETURNING id"
            ),
            {"pid": product_id, "url": url or f"https://img.example.com/{product_id}/{position}.png", "pos": position},
        ).scalar_one()
    )


def assign_key_to_new_order_item(db: Session, key: str) -> int:
    """Simulate fulfilment: create an order + order item and assign `key` to it. Returns the item id."""
    row = db.execute(text("SELECT id, product_id FROM license_keys WHERE key = :k"), {"k": key}).one()
    user_id = make_user(db)
    order_id = db.execute(
        text(
            "INSERT INTO orders (user_id, kind, status, subtotal_cents, total_cents, paid_at)"
            " VALUES (:u, 'checkout', 'paid', 1000, 1000, now()) RETURNING id"
        ),
        {"u": user_id},
    ).scalar_one()
    item_id = int(
        db.execute(
            text(
                "INSERT INTO order_items (order_id, product_id, product_name, price_kind, unit_amount_cents, quantity,"
                " line_total_cents) VALUES (:o, :p, 'x', 'one_time', 1000, 1, 1000) RETURNING id"
            ),
            {"o": order_id, "p": row.product_id},
        ).scalar_one()
    )
    db.execute(
        text("UPDATE license_keys SET order_item_id = :i, assigned_at = now() WHERE id = :id"),
        {"i": item_id, "id": row.id},
    )
    return item_id


def audit_rows(db: Session, action: str) -> list[dict[str, object]]:
    rows = db.execute(
        text(
            "SELECT actor_id, action, entity_type, entity_id, before, after FROM audit_log"
            " WHERE action = :a ORDER BY id"
        ),
        {"a": action},
    ).all()
    return [dict(r._mapping) for r in rows]
