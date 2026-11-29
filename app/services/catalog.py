"""Catalog use cases: the public storefront reads and the admin product editor.

Every admin change writes an audit row in the same transaction as the change. Uniqueness is
enforced by Postgres (UNIQUE on slugs, image positions, license keys); the service turns those
violations into clean 409s instead of checking first and racing.

Prices are immutable (a trigger rejects changes to amount, kind, interval, trial...). The only
operations offered are "add a price" and "deactivate a price".
"""

import csv
import io
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.errors import AppError, Conflict, NotFound
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories import catalog as repo
from app.schemas.catalog import (
    AdminCategoryOut,
    AdminPriceOut,
    AdminProductOut,
    AdminProductSummary,
    CategoryCreate,
    CategoryOut,
    CategoryRef,
    CategoryUpdate,
    ImageCreate,
    ImageOut,
    LicenseKeyLoadResult,
    LicenseKeyStats,
    PriceCreate,
    PriceOut,
    ProductCreate,
    ProductDetail,
    ProductSummary,
    ProductUpdate,
)
from app.schemas.common import Page

MAX_KEYS_PER_LOAD = 10_000
MAX_KEY_LENGTH = 200
MAX_QUERY_LENGTH = 100
_KEY_HEADERS = {"key", "keys", "license_key", "license key", "licensekey"}

# ---------------------------------------------------------------- pure helpers


def parse_license_keys_csv(body: str) -> list[str]:
    """Keys from a CSV or plain text body: the first column of each row. Blank rows are skipped,
    and so is a header row whose first cell is "key" / "license_key"."""
    keys: list[str] = []
    try:
        for i, row in enumerate(csv.reader(io.StringIO(body.lstrip("﻿")))):
            cell = row[0].strip() if row else ""
            if i == 0 and cell.lower() in _KEY_HEADERS:
                continue
            keys.append(cell)
    except csv.Error as exc:  # e.g. a field over csv's field size limit, or a NUL byte
        raise AppError("invalid_request", "Malformed CSV", field="keys", status=422) from exc
    return keys


def normalize_license_keys(raw: Sequence[str]) -> tuple[int, list[str]]:
    """Strip each key, drop blanks, dedupe (keeping first-seen order) and validate.
    Returns (number of non-blank keys received, unique keys)."""
    received = [k.strip() for k in raw if k.strip()]
    if len(received) > MAX_KEYS_PER_LOAD:
        raise AppError("too_many_keys", f"Load at most {MAX_KEYS_PER_LOAD} keys at a time", field="keys")
    for key in received:
        if len(key) > MAX_KEY_LENGTH:
            raise AppError("invalid_license_key", f"Keys are at most {MAX_KEY_LENGTH} characters", field="keys")
        if any(ch.isspace() or not ch.isprintable() for ch in key):
            raise AppError("invalid_license_key", "Keys can't contain spaces or control characters", field="keys")
    return len(received), list(dict.fromkeys(received))


def normalize_query(q: str | None) -> str | None:
    if q is None:
        return None
    q = " ".join(q.split())
    if not q:
        return None
    if len(q) > MAX_QUERY_LENGTH:
        raise AppError("query_too_long", f"Search at most {MAX_QUERY_LENGTH} characters", field="q")
    return q


_CURSOR_TYPES: dict[str, tuple[type, ...]] = {"name": (str, int), "newest": (int,), "rank": (int, int)}


def _decode(after: str | None, sort: str) -> list[Any] | None:
    values = decode_cursor(after)
    if values is None:
        return None
    types = _CURSOR_TYPES[sort]
    if len(values) != len(types) or not all(
        isinstance(v, t) and not isinstance(v, bool) for v, t in zip(values, types, strict=True)
    ):
        raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after")
    return values


def _constraint(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _guarded[T](session: Session, op: Callable[[], T], errors: dict[str, AppError]) -> T:
    """Run `op` in a savepoint; turn the named constraint violations into AppErrors. The
    savepoint keeps the outer transaction usable after a violation."""
    try:
        with session.begin_nested():
            return op()
    except IntegrityError as exc:
        error = errors.get(_constraint(exc) or "")
        if error is None:
            raise
        raise error from exc


def _slug_taken(what: str) -> Conflict:
    return Conflict("slug_taken", f"Another {what} already uses this slug", field="slug")


def _category_missing() -> AppError:
    return AppError("category_not_found", "Category not found", field="category_id", status=422)


_PRODUCT_ERRORS: dict[str, AppError] = {
    "products_slug_key": _slug_taken("product"),
    "products_category_id_fkey": _category_missing(),
}
_CATEGORY_ERRORS: dict[str, AppError] = {"categories_slug_key": _slug_taken("category")}


# ---------------------------------------------------------------- shaping


def _category_ref(p: repo.ProductRow) -> CategoryRef | None:
    if p.category_id is None or p.category_slug is None or p.category_name is None:
        return None
    return CategoryRef(id=p.category_id, slug=p.category_slug, name=p.category_name)


def _image(i: repo.ImageRow) -> ImageOut:
    return ImageOut(id=i.id, url=i.url, alt=i.alt, position=i.position)


def _price(p: repo.PriceRow) -> PriceOut:
    return PriceOut.model_validate(p, from_attributes=True)


def _admin_price(p: repo.PriceRow) -> AdminPriceOut:
    return AdminPriceOut.model_validate(p, from_attributes=True)


def _page[T](items: list[T], rows: list[repo.ProductRow], limit: int, *, sort: str, searching: bool) -> Page[T]:
    next_cursor = None
    if len(rows) > limit:
        next_cursor = encode_cursor(*repo.cursor_values(rows[limit - 1], sort=sort, searching=searching))
    return Page[T](items=items[:limit], next_cursor=next_cursor)


# ---------------------------------------------------------------- public catalog


def list_public_categories(session: Session) -> list[CategoryOut]:
    return [
        CategoryOut(id=c.id, slug=c.slug, name=c.name, position=c.position, product_count=c.product_count)
        for c in repo.list_categories(session, active_only=True)
    ]


def list_public_products(
    session: Session, *, category: str | None, q: str | None, after: str | None, limit: int | None
) -> Page[ProductSummary]:
    q = normalize_query(q)
    n = clamp_limit(limit)
    sort = "name"
    if category is not None and not repo.category_exists(session, slug=category):
        raise NotFound("category")
    rows = repo.search_products(
        session,
        statuses=["active"],
        category_slug=category,
        q=q,
        sort=sort,
        cursor=_decode(after, "rank" if q else sort),
        limit=n + 1,
    )
    page = rows[:n]
    ids = [p.id for p in page]
    prices = repo.prices_for(session, ids, active_only=True)
    images = repo.first_images(session, ids)
    items = [
        ProductSummary(
            id=p.id,
            slug=p.slug,
            name=p.name,
            category=_category_ref(p),
            delivers_license_key=p.delivers_license_key,
            image=_image(images[p.id]) if p.id in images else None,
            prices=[_price(pr) for pr in prices[p.id]],
        )
        for p in page
    ]
    return _page(items, rows, n, sort=sort, searching=q is not None)


def get_public_product(session: Session, slug: str) -> ProductDetail:
    """Draft and archived products are invisible to the public: same 404 as a missing slug."""
    p = repo.get_product_by_slug(session, slug)
    if p is None or p.status != "active":
        raise NotFound("product")
    return ProductDetail(
        id=p.id,
        slug=p.slug,
        name=p.name,
        description=p.description,
        category=_category_ref(p),
        delivers_license_key=p.delivers_license_key,
        has_download=p.download_url is not None,
        images=[_image(i) for i in repo.images_for(session, [p.id])[p.id]],
        prices=[_price(pr) for pr in repo.prices_for(session, [p.id], active_only=True)[p.id]],
    )


# ---------------------------------------------------------------- admin: products


def list_admin_products(
    session: Session,
    *,
    q: str | None,
    status: str | None,
    category: str | None,
    after: str | None,
    limit: int | None,
) -> Page[AdminProductSummary]:
    q = normalize_query(q)
    n = clamp_limit(limit)
    sort = "newest"
    rows = repo.search_products(
        session,
        statuses=[status] if status else None,
        category_slug=category,
        q=q,
        sort=sort,
        cursor=_decode(after, "rank" if q else sort),
        limit=n + 1,
    )
    page = rows[:n]
    ids = [p.id for p in page]
    counts = repo.active_price_counts(session, ids)
    images = repo.first_images(session, ids)
    items = [
        AdminProductSummary(
            id=p.id,
            slug=p.slug,
            name=p.name,
            status=p.status,
            category=_category_ref(p),
            delivers_license_key=p.delivers_license_key,
            active_price_count=counts[p.id],
            image=_image(images[p.id]) if p.id in images else None,
            updated_at=p.updated_at,
        )
        for p in page
    ]
    return _page(items, rows, n, sort=sort, searching=q is not None)


def _require_product(session: Session, product_id: int, *, for_update: bool = False) -> repo.ProductRow:
    p = repo.get_product(session, product_id, for_update=for_update)
    if p is None:
        raise NotFound("product")
    return p


def get_admin_product(session: Session, product_id: int) -> AdminProductOut:
    p = _require_product(session, product_id)
    return AdminProductOut(
        id=p.id,
        slug=p.slug,
        name=p.name,
        description=p.description,
        status=p.status,
        category=_category_ref(p),
        delivers_license_key=p.delivers_license_key,
        download_url=p.download_url,
        images=[_image(i) for i in repo.images_for(session, [p.id])[p.id]],
        prices=[_admin_price(pr) for pr in repo.prices_for(session, [p.id], active_only=False)[p.id]],
        created_at=p.created_at,
        updated_at=p.updated_at,
    )


def _check_category(session: Session, category_id: int | None) -> None:
    if category_id is not None and not repo.category_exists(session, category_id=category_id):
        raise _category_missing()


def create_product(session: Session, data: ProductCreate, *, actor_id: int | None, now: datetime) -> AdminProductOut:
    _check_category(session, data.category_id)
    product_id = _guarded(
        session,
        lambda: repo.insert_product(session, **data.model_dump(), now=now),
        _PRODUCT_ERRORS,
    )
    created = _require_product(session, product_id)
    audit.record(
        session,
        action="product.created",
        entity_type="product",
        entity_id=product_id,
        actor_id=actor_id,
        after=created.audit_view(),
    )
    session.commit()
    return get_admin_product(session, product_id)


def update_product(
    session: Session, product_id: int, data: ProductUpdate, *, actor_id: int | None, now: datetime
) -> AdminProductOut:
    current = _require_product(session, product_id, for_update=True)
    before = current.audit_view()
    after = {**before, **data.model_dump(exclude_unset=True)}
    if after == before:
        session.commit()
        return get_admin_product(session, product_id)
    if after["category_id"] != before["category_id"]:
        _check_category(session, after["category_id"])
    _guarded(session, lambda: repo.update_product(session, product_id, after, now=now), _PRODUCT_ERRORS)
    audit.record(
        session,
        action="product.updated",
        entity_type="product",
        entity_id=product_id,
        actor_id=actor_id,
        before={k: v for k, v in before.items() if after[k] != v},
        after={k: v for k, v in after.items() if before[k] != v},
    )
    session.commit()
    return get_admin_product(session, product_id)


# ---------------------------------------------------------------- admin: prices


def add_price(
    session: Session, product_id: int, data: PriceCreate, *, actor_id: int | None, now: datetime
) -> AdminPriceOut:
    _require_product(session, product_id, for_update=True)
    price = repo.insert_price(session, product_id=product_id, **data.model_dump())
    repo.touch_product(session, product_id, now=now)
    audit.record(
        session,
        action="price.created",
        entity_type="price",
        entity_id=price.id,
        actor_id=actor_id,
        after={"product_id": product_id, **data.model_dump()},
    )
    session.commit()
    return _admin_price(price)


def deactivate_price(session: Session, price_id: int, *, actor_id: int | None, now: datetime) -> AdminPriceOut:
    """Idempotent: deactivating an inactive price changes nothing and writes no audit row.
    Carts, orders and subscriptions that point at the price keep pointing at it."""
    price = repo.get_price(session, price_id, for_update=True)
    if price is None:
        raise NotFound("price")
    if repo.deactivate_price(session, price_id):
        repo.touch_product(session, price.product_id, now=now)
        audit.record(
            session,
            action="price.deactivated",
            entity_type="price",
            entity_id=price_id,
            actor_id=actor_id,
            before={"active": True},
            after={"active": False},
        )
    session.commit()
    updated = repo.get_price(session, price_id)
    assert updated is not None
    return _admin_price(updated)


# ---------------------------------------------------------------- admin: images


def add_image(session: Session, product_id: int, data: ImageCreate, *, actor_id: int | None, now: datetime) -> ImageOut:
    _require_product(session, product_id, for_update=True)
    position = data.position if data.position is not None else repo.next_image_position(session, product_id)
    image = _guarded(
        session,
        lambda: repo.insert_image(session, product_id=product_id, url=data.url, alt=data.alt, position=position),
        {
            "product_images_product_id_position_key": Conflict(
                "image_position_taken", "Another image already has this position", field="position"
            )
        },
    )
    repo.touch_product(session, product_id, now=now)
    audit.record(
        session,
        action="product_image.added",
        entity_type="product",
        entity_id=product_id,
        actor_id=actor_id,
        after={"image_id": image.id, "url": image.url, "alt": image.alt, "position": image.position},
    )
    session.commit()
    return _image(image)


def remove_image(session: Session, product_id: int, image_id: int, *, actor_id: int | None, now: datetime) -> None:
    _require_product(session, product_id, for_update=True)
    image = repo.delete_image(session, product_id=product_id, image_id=image_id)
    if image is None:
        raise NotFound("image")
    repo.touch_product(session, product_id, now=now)
    audit.record(
        session,
        action="product_image.removed",
        entity_type="product",
        entity_id=product_id,
        actor_id=actor_id,
        before={"image_id": image.id, "url": image.url, "alt": image.alt, "position": image.position},
    )
    session.commit()


# ---------------------------------------------------------------- admin: categories


def _admin_category(c: repo.CategoryRow) -> AdminCategoryOut:
    return AdminCategoryOut.model_validate(c, from_attributes=True)


def list_admin_categories(session: Session) -> list[AdminCategoryOut]:
    return [_admin_category(c) for c in repo.list_categories(session, active_only=False)]


def _require_category(session: Session, category_id: int) -> repo.CategoryRow:
    c = repo.get_category(session, category_id)
    if c is None:
        raise NotFound("category")
    return c


def create_category(session: Session, data: CategoryCreate, *, actor_id: int | None) -> AdminCategoryOut:
    category_id = _guarded(session, lambda: repo.insert_category(session, **data.model_dump()), _CATEGORY_ERRORS)
    audit.record(
        session,
        action="category.created",
        entity_type="category",
        entity_id=category_id,
        actor_id=actor_id,
        after=data.model_dump(),
    )
    session.commit()
    return _admin_category(_require_category(session, category_id))


def update_category(
    session: Session, category_id: int, data: CategoryUpdate, *, actor_id: int | None
) -> AdminCategoryOut:
    current = _require_category(session, category_id)
    before = {"slug": current.slug, "name": current.name, "position": current.position}
    after = {**before, **{k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}}
    if after != before:
        _guarded(session, lambda: repo.update_category(session, category_id, **after), _CATEGORY_ERRORS)
        audit.record(
            session,
            action="category.updated",
            entity_type="category",
            entity_id=category_id,
            actor_id=actor_id,
            before={k: v for k, v in before.items() if after[k] != v},
            after={k: v for k, v in after.items() if before[k] != v},
        )
    session.commit()
    return _admin_category(_require_category(session, category_id))


def delete_category(session: Session, category_id: int, *, actor_id: int | None) -> None:
    """Products in the category stay, uncategorised."""
    current = _require_category(session, category_id)
    repo.delete_category(session, category_id)
    audit.record(
        session,
        action="category.deleted",
        entity_type="category",
        entity_id=category_id,
        actor_id=actor_id,
        before={"slug": current.slug, "name": current.name, "position": current.position},
    )
    session.commit()


# ---------------------------------------------------------------- admin: license keys


def load_license_keys(
    session: Session, product_id: int, raw_keys: Sequence[str], *, actor_id: int | None
) -> LicenseKeyLoadResult:
    """Bulk load keys into a product's pool. Duplicates (within the request, or keys already in
    any pool) are skipped and counted, never moved or reassigned. The audit row records the
    counts, never the keys themselves."""
    product = _require_product(session, product_id)
    if not product.delivers_license_key:
        raise Conflict(
            "license_keys_not_enabled",
            "This product doesn't deliver license keys; enable delivers_license_key first",
        )
    received, unique = normalize_license_keys(raw_keys)
    inserted = repo.insert_license_keys(session, product_id, unique)
    result = LicenseKeyLoadResult(received=received, inserted=inserted, duplicates=received - inserted)
    audit.record(
        session,
        action="license_keys.loaded",
        entity_type="product",
        entity_id=product_id,
        actor_id=actor_id,
        after=result.model_dump(),
    )
    session.commit()
    return result


def license_key_stats(session: Session, product_id: int) -> LicenseKeyStats:
    _require_product(session, product_id)
    s = repo.license_key_stats(session, product_id)
    return LicenseKeyStats(product_id=product_id, free=s.free, assigned=s.assigned, revoked=s.revoked, total=s.total)
