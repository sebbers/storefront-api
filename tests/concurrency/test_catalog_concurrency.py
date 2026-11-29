"""Catalog races with real parallel transactions (committed_db truncates afterwards)."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text

from app.db import new_session, transaction
from app.errors import Conflict
from app.schemas.catalog import ProductCreate
from app.services import catalog as service

NOW = datetime(2026, 11, 29, tzinfo=UTC)


def make_product(slug: str, *, license: bool = True) -> int:
    with transaction() as s:
        return int(
            s.execute(
                text("INSERT INTO products (slug, name, delivers_license_key) VALUES (:s, :s, :lic) RETURNING id"),
                {"s": slug, "lic": license},
            ).scalar_one()
        )


def race(*jobs: Callable[[Any], Any]) -> list[Any]:
    """Run each job in its own thread and session, all released at the same moment. Returns each
    job's result or the exception it raised."""
    barrier = threading.Barrier(len(jobs))
    results: list[Any] = [None] * len(jobs)

    def run(i: int, job: Callable[[Any], Any]) -> None:
        session = new_session()
        try:
            barrier.wait(timeout=10)
            results[i] = job(session)
        except Exception as exc:
            session.rollback()
            results[i] = exc
        finally:
            session.close()

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


def test_overlapping_bulk_loads_insert_each_key_once(committed_db: None) -> None:
    product_id = make_product("race-keys")
    first = [f"RK-{i}" for i in range(0, 300)]
    second = [f"RK-{i}" for i in range(150, 450)]  # 150 keys overlap

    a, b = race(
        lambda s: service.load_license_keys(s, product_id, first, actor_id=None),
        lambda s: service.load_license_keys(s, product_id, second, actor_id=None),
    )
    assert not isinstance(a, Exception) and not isinstance(b, Exception), (a, b)
    assert a.inserted + b.inserted == 450
    assert a.duplicates + b.duplicates == 150
    with transaction() as s:
        assert service.license_key_stats(s, product_id).free == 450


def test_same_key_loaded_into_two_products_lands_in_exactly_one(committed_db: None) -> None:
    p1, p2 = make_product("race-a"), make_product("race-b")
    keys = [f"SHARED-{i}" for i in range(50)]
    a, b = race(
        lambda s: service.load_license_keys(s, p1, keys, actor_id=None),
        lambda s: service.load_license_keys(s, p2, keys, actor_id=None),
    )
    assert a.inserted + b.inserted == 50
    with transaction() as s:
        owners = s.execute(
            text("SELECT product_id, count(*) AS n FROM license_keys WHERE key LIKE 'SHARED-%' GROUP BY product_id")
        ).all()
    assert sum(r.n for r in owners) == 50


def test_two_admins_creating_the_same_slug(committed_db: None) -> None:
    def create(name: str) -> Callable[[Any], Any]:
        return lambda s: service.create_product(s, ProductCreate(slug="race-slug", name=name), actor_id=None, now=NOW)

    results = race(create("First"), create("Second"))
    created = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, Conflict)]
    assert len(created) == 1 and len(conflicts) == 1, results
    assert conflicts[0].code == "slug_taken"
    with transaction() as s:
        assert s.execute(text("SELECT count(*) FROM products WHERE slug = 'race-slug'")).scalar_one() == 1
        audits = s.execute(text("SELECT count(*) FROM audit_log WHERE action = 'product.created'")).scalar_one()
    assert audits == 1


@pytest.mark.parametrize("n", [4])
def test_concurrent_deactivations_audit_once(committed_db: None, n: int) -> None:
    product_id = make_product("race-price", license=False)
    with transaction() as s:
        price_id = s.execute(
            text("INSERT INTO prices (product_id, amount_cents, kind) VALUES (:p, 100, 'one_time') RETURNING id"),
            {"p": product_id},
        ).scalar_one()
    results = race(*[lambda s: service.deactivate_price(s, price_id, actor_id=None, now=NOW) for _ in range(n)])
    assert all(not isinstance(r, Exception) and r.active is False for r in results), results
    with transaction() as s:
        audits = s.execute(text("SELECT count(*) FROM audit_log WHERE action = 'price.deactivated'")).scalar_one()
    assert audits == 1
