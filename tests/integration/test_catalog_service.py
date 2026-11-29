"""Catalog repositories and services against real Postgres (rolled back per test)."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.errors import AppError, Conflict, NotFound
from app.repositories import catalog as repo
from app.schemas.catalog import CategoryCreate, CategoryUpdate, ImageCreate, PriceCreate, ProductCreate, ProductUpdate
from app.services import catalog as service
from tests.factories import make_user
from tests.factories.catalog import (
    assign_key_to_new_order_item,
    audit_rows,
    make_catalog_product,
    make_category,
    make_image,
    make_price,
)

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


@pytest.fixture
def admin_id(db: Session) -> int:
    return make_user(db, role="admin")


# ---------------------------------------------------------------- C9-adjacent: prices are immutable


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("amount_cents", 1),
        ("currency", "'EUR'"),
        ("kind", "'one_time'"),
        ("interval", "'year'"),
        ("interval_count", "2"),
        ("trial_days", "3"),
    ],
)
def test_c9_price_terms_cannot_be_updated(db: Session, column: str, value: str) -> None:
    product_id = make_catalog_product(db)
    price_id = make_price(db, product_id, amount_cents=4900, kind="recurring", interval="month")
    with pytest.raises(DBAPIError, match="prices are immutable"), db.begin_nested():
        db.execute(text(f"UPDATE prices SET {column} = {value} WHERE id = :id"), {"id": price_id})
    assert repo.get_price(db, price_id) is not None
    assert repo.get_price(db, price_id).amount_cents == 4900


def test_c9_price_cannot_move_to_another_product(db: Session) -> None:
    a, b = make_catalog_product(db), make_catalog_product(db)
    price_id = make_price(db, a)
    with pytest.raises(DBAPIError, match="prices are immutable"), db.begin_nested():
        db.execute(text("UPDATE prices SET product_id = :b WHERE id = :id"), {"b": b, "id": price_id})


def test_c9_changing_a_price_means_new_row_plus_deactivate(db: Session, admin_id: int) -> None:
    product_id = make_catalog_product(db)
    old = make_price(db, product_id, amount_cents=4900)
    new = service.add_price(db, product_id, PriceCreate(amount_cents=5900, kind="one_time"), actor_id=admin_id, now=NOW)
    service.deactivate_price(db, old, actor_id=admin_id, now=NOW)

    old_row = repo.get_price(db, old)
    assert old_row is not None and old_row.amount_cents == 4900 and not old_row.active
    assert new.amount_cents == 5900 and new.active
    public = service.get_public_product(db, repo.get_product(db, product_id).slug)
    assert [p.id for p in public.prices] == [new.id]
    admin = service.get_admin_product(db, product_id)
    assert {p.id for p in admin.prices} == {old, new.id}


def test_deactivate_is_idempotent_and_audits_once(db: Session, admin_id: int) -> None:
    price_id = make_price(db, make_catalog_product(db))
    first = service.deactivate_price(db, price_id, actor_id=admin_id, now=NOW)
    second = service.deactivate_price(db, price_id, actor_id=admin_id, now=NOW)
    assert not first.active and not second.active
    rows = [r for r in audit_rows(db, "price.deactivated") if r["entity_id"] == price_id]
    assert len(rows) == 1
    assert rows[0]["actor_id"] == admin_id


def test_deactivate_missing_price(db: Session) -> None:
    with pytest.raises(NotFound):
        service.deactivate_price(db, 999_999_999, actor_id=None, now=NOW)


def test_add_price_records_audit_and_touches_product(db: Session, admin_id: int) -> None:
    product_id = make_catalog_product(db)
    price = service.add_price(
        db,
        product_id,
        PriceCreate(amount_cents=900, kind="recurring", interval="month", trial_days=14),
        actor_id=admin_id,
        now=NOW,
    )
    (row,) = [r for r in audit_rows(db, "price.created") if r["entity_id"] == price.id]
    assert row["after"]["amount_cents"] == 900
    assert row["after"]["trial_days"] == 14
    assert repo.get_product(db, product_id).updated_at == NOW


def test_add_price_to_missing_product(db: Session) -> None:
    with pytest.raises(NotFound):
        service.add_price(db, 999_999_999, PriceCreate(amount_cents=1, kind="one_time"), actor_id=None, now=NOW)


# ---------------------------------------------------------------- products


def test_create_product_and_audit(db: Session, admin_id: int) -> None:
    cat = make_category(db, slug="svc-apps")
    out = service.create_product(
        db,
        ProductCreate(slug="svc-tidy", name="Tidy", category_id=cat, delivers_license_key=True),
        actor_id=admin_id,
        now=NOW,
    )
    assert out.status == "draft"
    assert out.category is not None and out.category.slug == "svc-apps"
    assert out.created_at == NOW
    (row,) = [r for r in audit_rows(db, "product.created") if r["entity_id"] == out.id]
    assert row["actor_id"] == admin_id
    assert row["after"]["slug"] == "svc-tidy"


def test_duplicate_slug_is_a_conflict_and_session_stays_usable(db: Session) -> None:
    make_catalog_product(db, slug="taken-slug")
    with pytest.raises(Conflict) as exc:
        service.create_product(db, ProductCreate(slug="taken-slug", name="Again"), actor_id=None, now=NOW)
    assert exc.value.code == "slug_taken" and exc.value.field == "slug"
    # The savepoint rolled back only the failed insert.
    assert repo.get_product_by_slug(db, "taken-slug") is not None


def test_create_with_unknown_category(db: Session) -> None:
    with pytest.raises(AppError) as exc:
        service.create_product(db, ProductCreate(slug="x-y", name="X", category_id=999_999_999), actor_id=None, now=NOW)
    assert exc.value.code == "category_not_found" and exc.value.status == 422


def test_update_product_writes_only_changed_fields_to_audit(db: Session, admin_id: int) -> None:
    product_id = make_catalog_product(db, slug="upd-before", name="Before", status="draft")
    out = service.update_product(
        db,
        product_id,
        ProductUpdate(name="After", status="active", slug="upd-after"),
        actor_id=admin_id,
        now=NOW,
    )
    assert (out.name, out.status, out.slug, out.updated_at) == ("After", "active", "upd-after", NOW)
    (row,) = [r for r in audit_rows(db, "product.updated") if r["entity_id"] == product_id]
    assert row["before"] == {"name": "Before", "status": "draft", "slug": "upd-before"}
    assert row["after"] == {"name": "After", "status": "active", "slug": "upd-after"}


def test_update_noop_writes_nothing(db: Session) -> None:
    product_id = make_catalog_product(db, name="Same")
    service.update_product(db, product_id, ProductUpdate(name="Same"), actor_id=None, now=NOW)
    assert not [r for r in audit_rows(db, "product.updated") if r["entity_id"] == product_id]


def test_update_can_clear_category_and_download(db: Session) -> None:
    cat = make_category(db)
    product_id = make_catalog_product(db, category_id=cat, download_url="https://dl.example/x")
    clear = ProductUpdate.model_validate({"category_id": None, "download_url": None})
    out = service.update_product(db, product_id, clear, actor_id=None, now=NOW)
    assert out.category is None and out.download_url is None


def test_update_slug_to_taken_one(db: Session) -> None:
    make_catalog_product(db, slug="slug-one")
    other = make_catalog_product(db, slug="slug-two")
    with pytest.raises(Conflict):
        service.update_product(db, other, ProductUpdate(slug="slug-one"), actor_id=None, now=NOW)


def test_update_missing_product(db: Session) -> None:
    with pytest.raises(NotFound):
        service.update_product(db, 999_999_999, ProductUpdate(name="x"), actor_id=None, now=NOW)


# ---------------------------------------------------------------- public visibility and search


def test_draft_and_archived_hidden_publicly(db: Session) -> None:
    make_catalog_product(db, slug="vis-active", name="Zz Visible One")
    make_catalog_product(db, slug="vis-draft", name="Zz Visible Draft", status="draft")
    make_catalog_product(db, slug="vis-archived", name="Zz Visible Archived", status="archived")
    page = service.list_public_products(db, category=None, q="Zz Visible", after=None, limit=None)
    assert [p.slug for p in page.items] == ["vis-active"]
    for slug in ("vis-draft", "vis-archived"):
        with pytest.raises(NotFound):
            service.get_public_product(db, slug)
    admin = service.list_admin_products(db, q="Zz Visible", status=None, category=None, after=None, limit=None)
    assert {p.slug for p in admin.items} == {"vis-active", "vis-draft", "vis-archived"}


def test_public_list_has_active_prices_and_first_image(db: Session) -> None:
    product_id = make_catalog_product(db, slug="pl-one", name="Qq Price List")
    yearly = make_price(db, product_id, amount_cents=9000, kind="recurring", interval="year")
    one_time = make_price(db, product_id, amount_cents=5000)
    monthly = make_price(db, product_id, amount_cents=900, kind="recurring", interval="month", trial_days=7)
    make_price(db, product_id, amount_cents=1, active=False)
    make_image(db, product_id, position=3)
    first = make_image(db, product_id, position=1)
    (item,) = service.list_public_products(db, category=None, q="Qq Price List", after=None, limit=None).items
    assert [p.id for p in item.prices] == [one_time, monthly, yearly]
    assert item.prices[1].trial_days == 7
    assert item.image is not None and item.image.id == first


def test_search_is_fuzzy_and_ranks_prefix_first(db: Session) -> None:
    make_catalog_product(db, slug="s-1", name="Photoshop Actions Bundle")
    make_catalog_product(db, slug="s-2", name="Pro Photoshop Brushes")
    make_catalog_product(db, slug="s-3", name="Unrelated Fonts")
    exact = service.list_public_products(db, category=None, q="photoshop", after=None, limit=None)
    assert [p.slug for p in exact.items][:2] == ["s-1", "s-2"]
    typo = service.list_public_products(db, category=None, q="Photshop Actions", after=None, limit=None)
    assert "s-1" in [p.slug for p in typo.items]
    assert "s-3" not in [p.slug for p in typo.items]


def test_search_treats_wildcards_literally(db: Session) -> None:
    make_catalog_product(db, slug="w-1", name="Save 100% Today")
    make_catalog_product(db, slug="w-2", name="Save 1000 Today")
    page = service.list_public_products(db, category=None, q="100%", after=None, limit=None)
    # "%" is matched literally: only the product whose name contains "100%" gets the substring rank.
    assert page.items[0].slug == "w-1"
    underscore = service.list_public_products(db, category=None, q="Save 1_0", after=None, limit=None)
    assert "w-2" not in [p.slug for p in underscore.items][:1]


def test_category_filter_and_unknown_category(db: Session) -> None:
    cat = make_category(db, slug="filter-cat")
    inside = make_catalog_product(db, category_id=cat)
    make_catalog_product(db)
    page = service.list_public_products(db, category="filter-cat", q=None, after=None, limit=None)
    assert [p.id for p in page.items] == [inside]
    with pytest.raises(NotFound):
        service.list_public_products(db, category="no-such-cat", q=None, after=None, limit=None)


@pytest.mark.parametrize("q", [None, "Keyset"])
def test_keyset_pagination_walks_every_row_once(db: Session, q: str | None) -> None:
    cat = make_category(db, slug=f"keyset-{(q or 'all').lower()}")
    ids = {make_catalog_product(db, name=f"Keyset Item {i:02}", category_id=cat) for i in range(7)}
    make_catalog_product(db, name="Keyset Draft", category_id=cat, status="draft")
    seen: list[int] = []
    after = None
    pages = 0
    while True:
        page = service.list_public_products(db, category=cat_slug(db, cat), q=q, after=after, limit=3)
        seen += [p.id for p in page.items]
        pages += 1
        if page.next_cursor is None:
            break
        after = page.next_cursor
    assert pages == 3
    assert len(seen) == len(set(seen)) == 7
    assert set(seen) == ids


def cat_slug(db: Session, category_id: int) -> str:
    return str(db.execute(text("SELECT slug FROM categories WHERE id = :id"), {"id": category_id}).scalar_one())


def test_admin_list_newest_first_with_status_filter(db: Session) -> None:
    cat = make_category(db, slug="admin-list")
    a = make_catalog_product(db, category_id=cat, status="draft")
    b = make_catalog_product(db, category_id=cat)
    c = make_catalog_product(db, category_id=cat, status="draft")
    page = service.list_admin_products(db, q=None, status=None, category="admin-list", after=None, limit=2)
    assert [p.id for p in page.items] == [c, b]
    rest = service.list_admin_products(db, q=None, status=None, category="admin-list", after=page.next_cursor, limit=2)
    assert [p.id for p in rest.items] == [a] and rest.next_cursor is None
    drafts = service.list_admin_products(db, q=None, status="draft", category="admin-list", after=None, limit=None)
    assert [p.id for p in drafts.items] == [c, a]


def test_categories_count_active_products_publicly_and_all_for_admin(db: Session) -> None:
    cat = make_category(db, slug="count-cat", position=0)
    make_catalog_product(db, category_id=cat)
    make_catalog_product(db, category_id=cat, status="draft")
    public = {c.slug: c.product_count for c in service.list_public_categories(db)}
    admin = {c.slug: c.product_count for c in service.list_admin_categories(db)}
    assert public["count-cat"] == 1
    assert admin["count-cat"] == 2


# ---------------------------------------------------------------- images and categories


def test_images_positions_and_conflict(db: Session, admin_id: int) -> None:
    product_id = make_catalog_product(db)
    a = service.add_image(db, product_id, ImageCreate(url="https://i.example/a.png"), actor_id=admin_id, now=NOW)
    b = service.add_image(db, product_id, ImageCreate(url="https://i.example/b.png"), actor_id=admin_id, now=NOW)
    assert (a.position, b.position) == (0, 1)
    with pytest.raises(Conflict) as exc:
        taken = ImageCreate(url="https://i.example/c.png", position=1)
        service.add_image(db, product_id, taken, actor_id=None, now=NOW)
    assert exc.value.code == "image_position_taken"
    service.remove_image(db, product_id, a.id, actor_id=admin_id, now=NOW)
    assert [i.id for i in service.get_admin_product(db, product_id).images] == [b.id]
    assert len([r for r in audit_rows(db, "product_image.added") if r["entity_id"] == product_id]) == 2
    assert len([r for r in audit_rows(db, "product_image.removed") if r["entity_id"] == product_id]) == 1
    with pytest.raises(NotFound):
        service.remove_image(db, product_id, a.id, actor_id=None, now=NOW)


def test_image_of_another_product_cannot_be_removed(db: Session) -> None:
    a, b = make_catalog_product(db), make_catalog_product(db)
    image = make_image(db, a)
    with pytest.raises(NotFound):
        service.remove_image(db, b, image, actor_id=None, now=NOW)


def test_category_crud_with_audit(db: Session, admin_id: int) -> None:
    created = service.create_category(db, CategoryCreate(slug="crud-cat", name="Crud"), actor_id=admin_id)
    with pytest.raises(Conflict):
        service.create_category(db, CategoryCreate(slug="crud-cat", name="Again"), actor_id=admin_id)
    updated = service.update_category(db, created.id, CategoryUpdate(name="Renamed", position=4), actor_id=admin_id)
    assert (updated.name, updated.position, updated.slug) == ("Renamed", 4, "crud-cat")
    product_id = make_catalog_product(db, category_id=created.id)
    service.delete_category(db, created.id, actor_id=admin_id)
    assert repo.get_product(db, product_id).category_id is None
    for action in ("category.created", "category.updated", "category.deleted"):
        assert [r for r in audit_rows(db, action) if r["entity_id"] == created.id], action
    with pytest.raises(NotFound):
        service.delete_category(db, created.id, actor_id=admin_id)


# ---------------------------------------------------------------- license keys


def test_license_key_load_dedupes_and_reports_counts(db: Session, admin_id: int) -> None:
    product_id = make_catalog_product(db, license=True)
    first = service.load_license_keys(db, product_id, ["K-1", "K-2", "K-2", " K-3 ", ""], actor_id=admin_id)
    assert (first.received, first.inserted, first.duplicates) == (4, 3, 1)
    second = service.load_license_keys(db, product_id, ["K-3", "K-4"], actor_id=admin_id)
    assert (second.received, second.inserted, second.duplicates) == (2, 1, 1)
    stats = service.license_key_stats(db, product_id)
    assert (stats.free, stats.assigned, stats.revoked, stats.total) == (4, 0, 0, 4)


def test_license_key_load_never_reassigns_or_moves_keys(db: Session) -> None:
    a = make_catalog_product(db, license=True)
    b = make_catalog_product(db, license=True)
    service.load_license_keys(db, a, ["NR-ASSIGNED", "NR-FREE"], actor_id=None)
    item_id = assign_key_to_new_order_item(db, "NR-ASSIGNED")

    again = service.load_license_keys(db, a, ["NR-ASSIGNED", "NR-FREE"], actor_id=None)
    other = service.load_license_keys(db, b, ["NR-ASSIGNED", "NR-FREE", "NR-NEW"], actor_id=None)
    assert (again.inserted, again.duplicates) == (0, 2)
    assert (other.inserted, other.duplicates) == (1, 2)

    rows = {
        r.key: r
        for r in db.execute(text("SELECT key, product_id, order_item_id FROM license_keys WHERE key LIKE 'NR-%'")).all()
    }
    assert rows["NR-ASSIGNED"].product_id == a and rows["NR-ASSIGNED"].order_item_id == item_id
    assert rows["NR-FREE"].product_id == a and rows["NR-FREE"].order_item_id is None
    assert rows["NR-NEW"].product_id == b
    stats = service.license_key_stats(db, a)
    assert (stats.free, stats.assigned) == (1, 1)


def test_license_key_stats_counts_revoked(db: Session) -> None:
    product_id = make_catalog_product(db, license=True)
    service.load_license_keys(db, product_id, ["RV-1", "RV-2", "RV-3"], actor_id=None)
    assign_key_to_new_order_item(db, "RV-1")
    assign_key_to_new_order_item(db, "RV-2")
    db.execute(text("UPDATE license_keys SET revoked_at = now() WHERE key = 'RV-2'"))
    s = service.license_key_stats(db, product_id)
    assert (s.free, s.assigned, s.revoked, s.total) == (1, 1, 1, 3)


def test_license_key_load_audits_counts_not_keys(db: Session, admin_id: int) -> None:
    product_id = make_catalog_product(db, license=True)
    service.load_license_keys(db, product_id, ["SECRET-KEY-1"], actor_id=admin_id)
    (row,) = [r for r in audit_rows(db, "license_keys.loaded") if r["entity_id"] == product_id]
    assert row["after"] == {"received": 1, "inserted": 1, "duplicates": 0}
    assert "SECRET-KEY-1" not in str(row)


def test_license_keys_need_a_key_delivering_product(db: Session) -> None:
    product_id = make_catalog_product(db, license=False)
    with pytest.raises(Conflict) as exc:
        service.load_license_keys(db, product_id, ["X"], actor_id=None)
    assert exc.value.code == "license_keys_not_enabled"
    with pytest.raises(NotFound):
        service.load_license_keys(db, 999_999_999, ["X"], actor_id=None)
