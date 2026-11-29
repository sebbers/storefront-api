"""Catalog SQL: categories, products, images, prices, the license key pool.

Every value is a bound parameter. The only SQL assembled at runtime is chosen from fixed
fragments in this module (sort order and cursor condition), never from input.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count

# ---------------------------------------------------------------- rows


@dataclass(frozen=True)
class CategoryRow:
    id: int
    slug: str
    name: str
    position: int
    product_count: int
    created_at: datetime


@dataclass(frozen=True)
class ProductRow:
    id: int
    slug: str
    name: str
    description: str
    status: str
    category_id: int | None
    category_slug: str | None
    category_name: str | None
    delivers_license_key: bool
    download_url: str | None
    created_at: datetime
    updated_at: datetime
    rank: int = 0

    def audit_view(self) -> dict[str, Any]:
        """What the audit log stores for a product: the editable columns."""
        return {
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "status": self.status,
            "category_id": self.category_id,
            "delivers_license_key": self.delivers_license_key,
            "download_url": self.download_url,
        }


@dataclass(frozen=True)
class PriceRow:
    id: int
    product_id: int
    amount_cents: int
    currency: str
    kind: str
    interval: str | None
    interval_count: int
    trial_days: int
    active: bool
    created_at: datetime


@dataclass(frozen=True)
class ImageRow:
    id: int
    product_id: int
    url: str
    alt: str
    position: int


@dataclass(frozen=True)
class KeyStats:
    free: int
    assigned: int
    revoked: int

    @property
    def total(self) -> int:
        return self.free + self.assigned + self.revoked


def _rows[T](cls: type[T], rows: Sequence[Row[Any]]) -> list[T]:
    return [cls(**r._mapping) for r in rows]


# ---------------------------------------------------------------- categories

_CATEGORY_COLS = "c.id, c.slug, c.name, c.position, c.created_at"


def list_categories(session: Session, *, active_only: bool) -> list[CategoryRow]:
    """Categories by position. product_count counts active products, or every product for admin."""
    count_filter = "AND p.status = 'active'" if active_only else ""
    rows = session.execute(
        text(
            f"""
            SELECT {_CATEGORY_COLS}, count(p.id)::int AS product_count
              FROM categories c
              LEFT JOIN products p ON p.category_id = c.id {count_filter}
             GROUP BY c.id
             ORDER BY c.position, c.name, c.id
            """
        )
    ).all()
    return _rows(CategoryRow, rows)


def get_category(session: Session, category_id: int) -> CategoryRow | None:
    row = session.execute(
        text(
            f"""
            SELECT {_CATEGORY_COLS},
                   (SELECT count(*)::int FROM products p WHERE p.category_id = c.id) AS product_count
              FROM categories c WHERE c.id = :id
            """
        ),
        {"id": category_id},
    ).one_or_none()
    return CategoryRow(**row._mapping) if row else None


def category_exists(session: Session, *, slug: str | None = None, category_id: int | None = None) -> bool:
    return bool(
        session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM categories"
                " WHERE (CAST(:slug AS text) IS NULL OR slug = :slug)"
                " AND (CAST(:id AS bigint) IS NULL OR id = :id))"
            ),
            {"slug": slug, "id": category_id},
        ).scalar_one()
    )


def insert_category(session: Session, *, slug: str, name: str, position: int) -> int:
    return int(
        session.execute(
            text("INSERT INTO categories (slug, name, position) VALUES (:slug, :name, :position) RETURNING id"),
            {"slug": slug, "name": name, "position": position},
        ).scalar_one()
    )


def update_category(session: Session, category_id: int, *, slug: str, name: str, position: int) -> None:
    session.execute(
        text("UPDATE categories SET slug = :slug, name = :name, position = :position WHERE id = :id"),
        {"id": category_id, "slug": slug, "name": name, "position": position},
    )


def delete_category(session: Session, category_id: int) -> bool:
    """Products in the category keep existing with category_id NULL (ON DELETE SET NULL)."""
    return execute_count(session, text("DELETE FROM categories WHERE id = :id"), {"id": category_id}) == 1


# ---------------------------------------------------------------- products

_PRODUCT_COLS = """
    p.id, p.slug, p.name, p.description, p.status, p.category_id,
    c.slug AS category_slug, c.name AS category_name,
    p.delivers_license_key, p.download_url, p.created_at, p.updated_at
"""

# Search rank: a prefix match beats a substring match beats a fuzzy (trigram) match; within a
# tier, closer trigram similarity wins. An integer, so the keyset cursor compares exactly.
_RANK = """
    (CASE WHEN p.name ILIKE :prefix ESCAPE '\\' THEN 2000
          WHEN p.name ILIKE :contains ESCAPE '\\' THEN 1000
          ELSE 0 END
     + round(similarity(p.name, :q) * 1000))::int
"""

# (ORDER BY, cursor condition, cursor columns) per sort. Fixed strings only.
_SORTS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "name": ("t.name, t.id", "(t.name, t.id) > (:c0, :c1)", ("name", "id")),
    "newest": ("t.id DESC", "t.id < :c0", ("id",)),
    "rank": ("t.rank DESC, t.id", "(t.rank < :c0 OR (t.rank = :c0 AND t.id > :c1))", ("rank", "id")),
}


def like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_products(
    session: Session,
    *,
    statuses: Sequence[str] | None,
    category_slug: str | None,
    q: str | None,
    sort: str,
    cursor: Sequence[Any] | None,
    limit: int,
) -> list[ProductRow]:
    """One page of products. `sort` is "name" or "newest"; any search (`q`) sorts by rank.
    Returns up to `limit` rows; callers ask for one extra to know whether there is a next page.

    The search matches a substring (ILIKE, served by the trigram GIN index) or a fuzzy match
    (`%`, trigram similarity above pg_trgm.similarity_threshold), so "photshop" still finds
    "Photoshop Actions"."""
    if q:
        sort = "rank"
    order_by, cursor_cond, _ = _SORTS[sort]
    rank = _RANK if q else "0"
    params: dict[str, Any] = {
        "statuses": list(statuses) if statuses is not None else None,
        "category": category_slug,
        "q": q,
        "prefix": f"{like_escape(q)}%" if q else None,
        "contains": f"%{like_escape(q)}%" if q else None,
        "limit": limit,
    }
    where_cursor = ""
    if cursor is not None:
        where_cursor = f"WHERE {cursor_cond}"
        params.update({f"c{i}": v for i, v in enumerate(cursor)})
    sql = f"""
        SELECT * FROM (
            SELECT {_PRODUCT_COLS}, {rank} AS rank
              FROM products p
              LEFT JOIN categories c ON c.id = p.category_id
             WHERE (CAST(:statuses AS text[]) IS NULL OR p.status = ANY(CAST(:statuses AS text[])))
               AND (CAST(:category AS text) IS NULL OR c.slug = :category)
               AND (CAST(:q AS text) IS NULL
                    OR p.name ILIKE :contains ESCAPE '\\'
                    OR p.name % :q)
        ) t
        {where_cursor}
        ORDER BY {order_by}
        LIMIT :limit
    """
    return _rows(ProductRow, session.execute(text(sql), params).all())


def cursor_values(row: ProductRow, *, sort: str, searching: bool) -> list[Any]:
    _, _, cols = _SORTS["rank" if searching else sort]
    return [getattr(row, c) for c in cols]


def get_product(session: Session, product_id: int, *, for_update: bool = False) -> ProductRow | None:
    lock = "FOR UPDATE OF p" if for_update else ""
    row = session.execute(
        text(
            f"SELECT {_PRODUCT_COLS} FROM products p LEFT JOIN categories c ON c.id = p.category_id"
            f" WHERE p.id = :id {lock}"
        ),
        {"id": product_id},
    ).one_or_none()
    return ProductRow(**row._mapping) if row else None


def get_product_by_slug(session: Session, slug: str) -> ProductRow | None:
    row = session.execute(
        text(
            f"SELECT {_PRODUCT_COLS} FROM products p LEFT JOIN categories c ON c.id = p.category_id WHERE p.slug = :s"
        ),
        {"s": slug},
    ).one_or_none()
    return ProductRow(**row._mapping) if row else None


def insert_product(
    session: Session,
    *,
    slug: str,
    name: str,
    description: str,
    status: str,
    category_id: int | None,
    delivers_license_key: bool,
    download_url: str | None,
    now: datetime,
) -> int:
    return int(
        session.execute(
            text(
                """
                INSERT INTO products (slug, name, description, status, category_id, delivers_license_key,
                                      download_url, created_at, updated_at)
                VALUES (:slug, :name, :description, :status, :category_id, :lic, :download_url, :now, :now)
                RETURNING id
                """
            ),
            {
                "slug": slug,
                "name": name,
                "description": description,
                "status": status,
                "category_id": category_id,
                "lic": delivers_license_key,
                "download_url": download_url,
                "now": now,
            },
        ).scalar_one()
    )


def update_product(session: Session, product_id: int, fields: dict[str, Any], *, now: datetime) -> None:
    """Write the editable columns of a product. `fields` holds every editable column."""
    session.execute(
        text(
            """
            UPDATE products
               SET slug = :slug, name = :name, description = :description, status = :status,
                   category_id = :category_id, delivers_license_key = :delivers_license_key,
                   download_url = :download_url, updated_at = :now
             WHERE id = :id
            """
        ),
        {**fields, "id": product_id, "now": now},
    )


def touch_product(session: Session, product_id: int, *, now: datetime) -> None:
    session.execute(text("UPDATE products SET updated_at = :now WHERE id = :id"), {"id": product_id, "now": now})


# ---------------------------------------------------------------- prices

_PRICE_COLS = "id, product_id, amount_cents, currency, kind, interval, interval_count, trial_days, active, created_at"


def prices_for(session: Session, product_ids: Sequence[int], *, active_only: bool) -> dict[int, list[PriceRow]]:
    """Prices grouped by product. Public order: one-time first, then monthly, then yearly, cheapest
    first. Admin (all prices): newest first."""
    if not product_ids:
        return {}
    order = (
        "kind, CASE interval WHEN 'month' THEN 0 WHEN 'year' THEN 1 ELSE 2 END, interval_count, amount_cents, id"
        if active_only
        else "id DESC"
    )
    rows = session.execute(
        text(
            f"SELECT {_PRICE_COLS} FROM prices"
            " WHERE product_id = ANY(:ids) AND (active OR NOT :active_only)"
            f" ORDER BY product_id, {order}"
        ),
        {"ids": list(product_ids), "active_only": active_only},
    ).all()
    grouped: dict[int, list[PriceRow]] = {pid: [] for pid in product_ids}
    for price in _rows(PriceRow, rows):
        grouped[price.product_id].append(price)
    return grouped


def active_price_counts(session: Session, product_ids: Sequence[int]) -> dict[int, int]:
    if not product_ids:
        return {}
    rows = session.execute(
        text("SELECT product_id, count(*)::int AS n FROM prices WHERE active AND product_id = ANY(:ids) GROUP BY 1"),
        {"ids": list(product_ids)},
    ).all()
    counts = dict.fromkeys(product_ids, 0)
    counts.update({r.product_id: r.n for r in rows})
    return counts


def get_price(session: Session, price_id: int, *, for_update: bool = False) -> PriceRow | None:
    lock = "FOR UPDATE" if for_update else ""
    row = session.execute(
        text(f"SELECT {_PRICE_COLS} FROM prices WHERE id = :id {lock}"), {"id": price_id}
    ).one_or_none()
    return PriceRow(**row._mapping) if row else None


def insert_price(
    session: Session,
    *,
    product_id: int,
    amount_cents: int,
    currency: str,
    kind: str,
    interval: str | None,
    interval_count: int,
    trial_days: int,
) -> PriceRow:
    row = session.execute(
        text(
            f"""
            INSERT INTO prices (product_id, amount_cents, currency, kind, interval, interval_count, trial_days)
            VALUES (:product_id, :amount_cents, :currency, :kind, :interval, :interval_count, :trial_days)
            RETURNING {_PRICE_COLS}
            """
        ),
        {
            "product_id": product_id,
            "amount_cents": amount_cents,
            "currency": currency,
            "kind": kind,
            "interval": interval,
            "interval_count": interval_count,
            "trial_days": trial_days,
        },
    ).one()
    return PriceRow(**row._mapping)


def deactivate_price(session: Session, price_id: int) -> bool:
    """`active` is the one column the immutability trigger lets change. True if it changed."""
    return (
        execute_count(session, text("UPDATE prices SET active = false WHERE id = :id AND active"), {"id": price_id})
        == 1
    )


# ---------------------------------------------------------------- images


def images_for(session: Session, product_ids: Sequence[int]) -> dict[int, list[ImageRow]]:
    if not product_ids:
        return {}
    rows = session.execute(
        text(
            "SELECT id, product_id, url, alt, position FROM product_images"
            " WHERE product_id = ANY(:ids) ORDER BY product_id, position, id"
        ),
        {"ids": list(product_ids)},
    ).all()
    grouped: dict[int, list[ImageRow]] = {pid: [] for pid in product_ids}
    for image in _rows(ImageRow, rows):
        grouped[image.product_id].append(image)
    return grouped


def first_images(session: Session, product_ids: Sequence[int]) -> dict[int, ImageRow]:
    if not product_ids:
        return {}
    rows = session.execute(
        text(
            "SELECT DISTINCT ON (product_id) id, product_id, url, alt, position FROM product_images"
            " WHERE product_id = ANY(:ids) ORDER BY product_id, position, id"
        ),
        {"ids": list(product_ids)},
    ).all()
    return {image.product_id: image for image in _rows(ImageRow, rows)}


def next_image_position(session: Session, product_id: int) -> int:
    return int(
        session.execute(
            text("SELECT coalesce(max(position) + 1, 0) FROM product_images WHERE product_id = :pid"),
            {"pid": product_id},
        ).scalar_one()
    )


def insert_image(session: Session, *, product_id: int, url: str, alt: str, position: int) -> ImageRow:
    row = session.execute(
        text(
            "INSERT INTO product_images (product_id, url, alt, position) VALUES (:pid, :url, :alt, :position)"
            " RETURNING id, product_id, url, alt, position"
        ),
        {"pid": product_id, "url": url, "alt": alt, "position": position},
    ).one()
    return ImageRow(**row._mapping)


def delete_image(session: Session, *, product_id: int, image_id: int) -> ImageRow | None:
    row = session.execute(
        text(
            "DELETE FROM product_images WHERE id = :id AND product_id = :pid"
            " RETURNING id, product_id, url, alt, position"
        ),
        {"id": image_id, "pid": product_id},
    ).one_or_none()
    return ImageRow(**row._mapping) if row else None


# ---------------------------------------------------------------- license keys


def insert_license_keys(session: Session, product_id: int, keys: Sequence[str]) -> int:
    """Add keys to a product's pool and return how many were new. A key that already exists,
    for this product or any other, is left exactly as it is: ON CONFLICT DO NOTHING never
    touches an assigned or revoked key, so loading can't reassign one. Concurrent loads of
    the same key are safe too: the second insert waits for the first and then skips it."""
    if not keys:
        return 0
    return len(
        session.execute(
            text(
                "INSERT INTO license_keys (product_id, key) SELECT :pid, k FROM unnest(CAST(:keys AS text[])) AS k"
                " ON CONFLICT (key) DO NOTHING RETURNING id"
            ),
            {"pid": product_id, "keys": list(keys)},
        ).all()
    )


def license_key_stats(session: Session, product_id: int) -> KeyStats:
    row = session.execute(
        text(
            """
            SELECT count(*) FILTER (WHERE order_item_id IS NULL AND revoked_at IS NULL)::int AS free,
                   count(*) FILTER (WHERE order_item_id IS NOT NULL AND revoked_at IS NULL)::int AS assigned,
                   count(*) FILTER (WHERE revoked_at IS NOT NULL)::int AS revoked
              FROM license_keys WHERE product_id = :pid
            """
        ),
        {"pid": product_id},
    ).one()
    return KeyStats(free=row.free, assigned=row.assigned, revoked=row.revoked)
