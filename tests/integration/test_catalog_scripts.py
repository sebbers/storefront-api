"""scripts/seed.py and scripts/create_admin.py against the test database (rolled back)."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.passwords import verify
from app.auth.sessions import create_session, load_user
from app.services import catalog as service
from scripts import seed as seed_script
from scripts.create_admin import create_or_promote
from tests.factories import make_user
from tests.factories.catalog import audit_rows


def counts(db: Session) -> dict[str, int]:
    tables = ("categories", "products", "prices", "product_images", "license_keys", "users")
    return {t: int(db.execute(text(f"SELECT count(*) FROM {t}")).scalar_one()) for t in tables}


def test_seed_loads_demo_catalog(db: Session) -> None:
    before = counts(db)
    summary = seed_script.seed(db)
    after = counts(db)
    assert after["categories"] - before["categories"] == len(seed_script.CATEGORIES) == 6
    assert after["products"] - before["products"] == len(seed_script.PRODUCTS) >= 20
    assert summary.customers_added == 2

    public = service.list_public_products(db, category=None, q=None, after=None, limit=100)
    kinds = {(p.kind, p.interval) for item in public.items for p in item.prices}
    assert {("one_time", None), ("recurring", "month"), ("recurring", "year")} <= kinds
    assert any(p.trial_days > 0 for item in public.items for p in item.prices)
    assert all(item.image is not None and "picsum.photos/seed/" in item.image.url for item in public.items)
    assert {c.slug for c in service.list_public_categories(db)} >= {"desktop-apps", "developer-apis"}

    # Every key-delivering product has a pool; drafts stay hidden.
    for p in seed_script.PRODUCTS:
        row = db.execute(text("SELECT id FROM products WHERE slug = :s"), {"s": p.slug}).scalar_one()
        if p.license:
            assert service.license_key_stats(db, row).free == seed_script.KEYS_PER_PRODUCT
    assert any(p.status == "draft" for p in seed_script.PRODUCTS)
    assert "pitch-deck-template" not in {i.slug for i in public.items}


def test_seed_is_idempotent(db: Session) -> None:
    seed_script.seed(db)
    first = counts(db)
    again = seed_script.seed(db)
    assert counts(db) == first
    assert (again.prices_added, again.keys_added, again.customers_added) == (0, 0, 0)


def test_seed_never_edits_an_existing_price(db: Session) -> None:
    seed_script.seed(db)
    pid = db.execute(text("SELECT id FROM products WHERE slug = 'tidy-desk'")).scalar_one()
    db.execute(text("UPDATE prices SET active = false WHERE product_id = :p"), {"p": pid})
    seed_script.seed(db)
    rows = db.execute(
        text("SELECT amount_cents, active FROM prices WHERE product_id = :p ORDER BY id"), {"p": pid}
    ).all()
    # The old price stays inactive; the seed added a fresh active one with the same terms.
    assert [(r.amount_cents, r.active) for r in rows] == [(2900, False), (2900, True)]


def test_seed_follows_an_edited_price_and_deactivates_the_old_one(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_script.seed(db)
    pid = db.execute(text("SELECT id FROM products WHERE slug = 'tidy-desk'")).scalar_one()
    edited = [replace(p, prices=(seed_script.P(3900),)) if p.slug == "tidy-desk" else p for p in seed_script.PRODUCTS]
    monkeypatch.setattr(seed_script, "PRODUCTS", edited)
    summary = seed_script.seed(db)
    assert (summary.prices_added, summary.prices_deactivated) == (1, 1)
    rows = db.execute(
        text("SELECT amount_cents, active FROM prices WHERE product_id = :p ORDER BY id"), {"p": pid}
    ).all()
    # The 2900 price is kept (it may be on old orders) but no longer offered.
    assert [(r.amount_cents, r.active) for r in rows] == [(2900, False), (3900, True)]
    detail = service.get_public_product(db, "tidy-desk")
    assert [p.amount_cents for p in detail.prices] == [3900]
    # Running the edited file again changes nothing.
    again = seed_script.seed(db)
    assert (again.prices_added, again.prices_deactivated) == (0, 0)


def test_seed_deactivates_a_price_added_outside_the_file(db: Session) -> None:
    seed_script.seed(db)
    pid = db.execute(text("SELECT id FROM products WHERE slug = 'tidy-desk'")).scalar_one()
    db.execute(
        text(
            "INSERT INTO prices (product_id, amount_cents, currency, kind, interval, interval_count, trial_days)"
            " VALUES (:p, 100, 'USD', 'one_time', NULL, 1, 0)"
        ),
        {"p": pid},
    )
    assert seed_script.seed(db).prices_deactivated == 1
    active = db.execute(
        text("SELECT amount_cents FROM prices WHERE product_id = :p AND active ORDER BY id"), {"p": pid}
    ).scalars()
    assert list(active) == [2900]


def test_demo_license_keys_are_deterministic_and_distinct() -> None:
    a = seed_script.demo_license_key("tidy-desk", 0)
    assert a == seed_script.demo_license_key("tidy-desk", 0)
    assert a != seed_script.demo_license_key("tidy-desk", 1)
    assert len(a.split("-")) == 5


def test_seed_refuses_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    class Prod:
        env = "prod"

    monkeypatch.setattr(seed_script, "get_settings", lambda: Prod())
    assert seed_script.main([]) == 2


def test_create_admin_creates_with_argon2(db: Session) -> None:
    result = create_or_promote(db, email="new-admin@example.com", password="long enough password", name="Ops")
    assert result.created and not result.promoted
    row = db.execute(text("SELECT role, password_hash, name FROM users WHERE id = :id"), {"id": result.user_id}).one()
    assert row.role == "admin" and row.name == "Ops"
    assert row.password_hash.startswith("$argon2id$")
    assert verify(row.password_hash, "long enough password")
    assert [r["entity_id"] for r in audit_rows(db, "user.admin_created")] == [result.user_id]


def test_create_admin_promotes_and_is_idempotent(db: Session) -> None:
    user_id = make_user(db, email="promote-me@example.com")
    old_hash = db.execute(text("SELECT password_hash FROM users WHERE id = :id"), {"id": user_id}).scalar_one()
    first = create_or_promote(db, email="Promote-Me@example.com", password=None)
    second = create_or_promote(db, email="promote-me@example.com", password=None)
    assert (first.user_id, first.promoted, second.promoted) == (user_id, True, False)
    row = db.execute(text("SELECT role, password_hash FROM users WHERE id = :id"), {"id": user_id}).one()
    assert row.role == "admin" and row.password_hash == old_hash
    rows = [r for r in audit_rows(db, "user.promoted_to_admin") if r["entity_id"] == user_id]
    assert len(rows) == 1 and rows[0]["before"] == {"role": "customer"}


def test_create_admin_reset_password(db: Session) -> None:
    user_id = make_user(db, email="reset-me@example.com", role="admin")
    result = create_or_promote(db, email="reset-me@example.com", password="a brand new password", reset_password=True)
    assert result.password_changed
    ph = db.execute(text("SELECT password_hash FROM users WHERE id = :id"), {"id": user_id}).scalar_one()
    assert verify(ph, "a brand new password")


def test_create_admin_reset_password_signs_the_user_out_everywhere(db: Session) -> None:
    now = datetime.now(UTC)
    user_id = make_user(db, email="compromised@example.com", role="admin")
    bystander = make_user(db, email="bystander@example.com", role="admin")
    stolen = [create_session(db, user_id, now=now), create_session(db, user_id, now=now)]
    other = create_session(db, bystander, now=now)

    result = create_or_promote(
        db, email="compromised@example.com", password="a brand new password", reset_password=True
    )

    assert result.sessions_revoked == 2
    assert all(load_user(db, token, now=now) is None for token in stolen)
    assert load_user(db, other, now=now) is not None
    rows = [r for r in audit_rows(db, "user.password_reset_by_script") if r["entity_id"] == user_id]
    assert len(rows) == 1 and rows[0]["after"] == {"sessions_revoked": 2}


def test_create_admin_promote_without_reset_keeps_sessions(db: Session) -> None:
    now = datetime.now(UTC)
    user_id = make_user(db, email="keep-sessions@example.com")
    token = create_session(db, user_id, now=now)
    result = create_or_promote(db, email="keep-sessions@example.com", password=None)
    assert result.promoted and result.sessions_revoked == 0
    assert load_user(db, token, now=now) is not None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"email": "nobody@example.com", "password": None}, "needs a password"),
        ({"email": "short@example.com", "password": "short"}, "at least"),
        ({"email": "not-an-email", "password": "long enough password"}, "not an email"),
        ({"email": "x@example.com", "password": None, "reset_password": True}, "needs --password"),
    ],
)
def test_create_admin_rejects_bad_input(db: Session, kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        create_or_promote(db, **kwargs)  # type: ignore[arg-type]
