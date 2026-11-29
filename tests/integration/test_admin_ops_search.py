"""Admin order and customer search: matching (number, email, name, fuzzy), LIKE escaping,
relevance ranking, filters, and keyset pagination that stays stable with ties and inserts."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.errors import AppError
from app.services import admin_ops as service
from tests.factories import make_user
from tests.factories.ops import T0, make_order, make_payment, make_refund


def numbers(page: Any) -> list[str]:
    return [o.number for o in page.items]


def search(db: Session, q: str, **kw: Any) -> list[str]:
    return numbers(service.list_orders(db, q=q, limit=100, **kw))


@pytest.fixture
def people(db: Session) -> dict[str, int]:
    return {
        "bart": make_user(db, email="bart.q@people.test", name="Bartholomew Quigley"),
        "zelda": make_user(db, email="zelda.quux@people.test", name="Zelda Fitzgerald"),
        "under": make_user(db, email="a_b@esc.test", name="Under Score"),
        "plain": make_user(db, email="axb@esc.test", name="Plain Letters"),
        "pct": make_user(db, email="pct@esc.test", name="Hundred 100% Pure"),
    }


@pytest.fixture
def orders(db: Session, people: dict[str, int]) -> dict[str, int]:
    return {
        "bart1": make_order(db, people["bart"], number="SF-90001"),
        "bart2": make_order(db, people["bart"], number="SF-90002"),
        "zelda": make_order(db, people["zelda"], number="SF-19000"),
        "under": make_order(db, people["under"], number="SF-31001"),
        "plain": make_order(db, people["plain"], number="SF-31002"),
        "pct": make_order(db, people["pct"], number="SF-31003"),
    }


# ---------------------------------------------------------------- matching


def test_search_by_exact_and_partial_order_number(db: Session, orders: dict[str, int]) -> None:
    assert search(db, "SF-90001") == ["SF-90001"]
    assert set(search(db, "9000")) == {"SF-90001", "SF-90002", "SF-19000"}
    assert search(db, "sf-90002") == ["SF-90002"]  # case-insensitive


def test_search_by_customer_email_and_name(db: Session, orders: dict[str, int]) -> None:
    assert set(search(db, "zelda.qu")) == {"SF-19000"}
    assert set(search(db, "QUIGLEY")) == {"SF-90001", "SF-90002"}
    assert set(search(db, "people.test")) == {"SF-90001", "SF-90002", "SF-19000"}


def test_search_finds_a_name_with_a_typo(db: Session, orders: dict[str, int]) -> None:
    assert set(search(db, "Bartholomew Quiglee")) == {"SF-90001", "SF-90002"}


def test_search_excludes_non_matches(db: Session, orders: dict[str, int]) -> None:
    assert search(db, "nobody-matches-this-xyz") == []


def test_like_wildcards_in_the_query_match_literally(db: Session, orders: dict[str, int]) -> None:
    # Unescaped, "%" would match every order and "_" any single character.
    assert search(db, "%") == ["SF-31003"]
    assert search(db, "_") == ["SF-31001"]
    assert search(db, "a_b@esc") == ["SF-31001"]
    assert search(db, "100%") == ["SF-31003"]
    assert "SF-31002" not in search(db, "a_b")


def test_backslash_in_the_query_is_literal(db: Session, people: dict[str, int]) -> None:
    make_order(db, make_user(db, email="slash@esc.test", name="Back\\Slash"), number="SF-31004")
    assert search(db, "k\\s") == ["SF-31004"]


def test_whitespace_query_is_no_search(db: Session, orders: dict[str, int]) -> None:
    assert len(search(db, "   ")) >= len(orders)


# ---------------------------------------------------------------- relevance


def test_relevance_ranks_exact_then_prefix_then_substring(db: Session) -> None:
    substring = make_order(db, make_user(db, email="inexact@rel.test", name="Substring Person"))
    prefix = make_order(db, make_user(db, email="exact@rel.testing", name="Prefix Person"))
    exact = make_order(db, make_user(db, email="exact@rel.test", name="Exact Person"))
    page = service.list_orders(db, q="exact@rel.test", sort="relevance", limit=100)
    assert [o.id for o in page.items] == [exact, prefix, substring]


def test_relevance_ranks_name_prefix_then_substring_then_fuzzy(db: Session) -> None:
    fuzzy = make_order(db, make_user(db, email="f@rel.test", name="Bart Quiglee"))
    substring = make_order(db, make_user(db, email="s@rel.test", name="Bart Quigley"))
    prefix = make_order(db, make_user(db, email="p@rel.test", name="Quigley Adams"))
    make_order(db, make_user(db, email="n@rel.test", name="Unrelated Name"))
    page = service.list_orders(db, q="quigley", sort="relevance", limit=100)
    assert [o.id for o in page.items] == [prefix, substring, fuzzy]


def test_relevance_number_exact_beats_number_substring(db: Session) -> None:
    user = make_user(db)
    target = make_order(db, user, number="SF-77777")
    other = make_order(db, user, number="SF-777770")
    page = service.list_orders(db, q="SF-77777", sort="relevance", limit=100)
    assert [o.id for o in page.items][:2] == [target, other]


def test_relevance_needs_a_query(db: Session) -> None:
    with pytest.raises(AppError) as exc:
        service.list_orders(db, sort="relevance")
    assert exc.value.code == "relevance_needs_query"


# ---------------------------------------------------------------- filters and sorts


def test_filters_status_kind_customer_and_dates(db: Session) -> None:
    a = make_user(db)
    b = make_user(db)
    paid_old = make_order(db, a, created_at=T0)
    pending = make_order(db, a, status="pending", created_at=T0 + timedelta(days=1))
    renewal = make_order(db, b, kind="renewal", created_at=T0 + timedelta(days=2))

    def ids(**kw: Any) -> set[int]:
        return {o.id for o in service.list_orders(db, limit=100, **kw).items}

    assert ids(status="pending") >= {pending}
    assert paid_old not in ids(status="pending")
    assert ids(kind="renewal") >= {renewal} and pending not in ids(kind="renewal")
    assert ids(customer_id=a) == {paid_old, pending}
    assert ids(customer_id=a, created_from=T0 + timedelta(hours=1)) == {pending}
    assert ids(customer_id=a, created_to=T0 + timedelta(hours=1)) == {paid_old}
    # from is inclusive, to is exclusive
    assert ids(customer_id=a, created_from=T0, created_to=T0 + timedelta(days=1)) == {paid_old}
    # a naive datetime is UTC
    assert ids(customer_id=a, created_from=(T0 + timedelta(hours=1)).replace(tzinfo=None)) == {pending}


def test_sort_by_total_both_directions(db: Session) -> None:
    user = make_user(db)
    small = make_order(db, user, total_cents=100)
    big = make_order(db, user, total_cents=9900)
    mid = make_order(db, user, total_cents=500)
    desc = [o.id for o in service.list_orders(db, customer_id=user, sort="total").items]
    asc = [o.id for o in service.list_orders(db, customer_id=user, sort="total", direction="asc").items]
    assert desc == [big, mid, small]
    assert asc == [small, mid, big]


def test_item_count_and_customer_on_summaries(db: Session) -> None:
    user = make_user(db, email="sum@ops.test", name="Sum Mary")
    order_id = make_order(db, user, total_cents=900, quantity=3)
    item = service.list_orders(db, customer_id=user).items[0]
    assert item.id == order_id
    assert item.item_count == 3
    assert (item.customer.email, item.customer.name) == ("sum@ops.test", "Sum Mary")
    assert item.total_cents == 900 and item.currency == "USD"


# ---------------------------------------------------------------- keyset pagination


def walk(db: Session, limit: int, **kw: Any) -> list[int]:
    seen: list[int] = []
    after = None
    for _ in range(100):
        page = service.list_orders(db, limit=limit, after=after, **kw)
        seen.extend(o.id for o in page.items)
        if page.next_cursor is None:
            return seen
        after = page.next_cursor
    raise AssertionError("pagination did not end")


@pytest.mark.parametrize("sort", ["created_at", "total"])
@pytest.mark.parametrize("direction", ["desc", "asc"])
def test_keyset_is_stable_with_ties(db: Session, sort: str, direction: str) -> None:
    user = make_user(db)
    # Seven rows share both the timestamp and the total; three differ.
    tied = [make_order(db, user, created_at=T0, total_cents=500) for _ in range(7)]
    others = [
        make_order(db, user, created_at=T0 + timedelta(minutes=i + 1), total_cents=500 + 100 * (i + 1))
        for i in range(3)
    ]
    for limit in (1, 2, 3, 4):
        seen = walk(db, limit, customer_id=user, sort=sort, direction=direction)
        assert len(seen) == len(set(seen)) == 10
        assert set(seen) == set(tied + others)
        if direction == "desc":
            assert seen[:3] == list(reversed(others))
            assert seen[3:] == sorted(tied, reverse=True)
        else:
            assert seen[:7] == sorted(tied)
            assert seen[7:] == others


def test_keyset_is_stable_with_relevance_ties(db: Session) -> None:
    user = make_user(db, email="tie@rel.test", name="Tie Breaker")
    ids = [make_order(db, user) for _ in range(5)]
    seen = walk(db, 2, q="tie@rel.test", sort="relevance")
    assert seen == sorted(ids, reverse=True)


def test_rows_inserted_between_pages_neither_repeat_nor_shift(db: Session) -> None:
    user = make_user(db)
    ids = [make_order(db, user, created_at=T0 + timedelta(minutes=i)) for i in range(6)]
    first = service.list_orders(db, customer_id=user, limit=3)
    assert [o.id for o in first.items] == ids[::-1][:3]
    make_order(db, user, created_at=T0 + timedelta(days=1))  # newer than everything: lands on page 1
    second = service.list_orders(db, customer_id=user, limit=3, after=first.next_cursor)
    assert [o.id for o in second.items] == ids[::-1][3:]
    assert second.next_cursor is None


def test_cursor_from_another_sort_is_rejected(db: Session) -> None:
    user = make_user(db)
    for _ in range(3):
        make_order(db, user)
    cursor = service.list_orders(db, customer_id=user, limit=1).next_cursor
    with pytest.raises(AppError) as exc:
        service.list_orders(db, customer_id=user, limit=1, sort="total", after=cursor)
    assert exc.value.code == "invalid_cursor"
    with pytest.raises(AppError):
        service.list_orders(db, customer_id=user, after="not-a-cursor")
    with pytest.raises(AppError):
        service.list_customers(db, after=cursor)


# ---------------------------------------------------------------- customers


def test_customer_search_counts_and_net_spend(db: Session) -> None:
    user = make_user(db, email="spender@cust.test", name="Big Spender")
    paid = make_order(db, user, total_cents=5000)
    make_order(db, user, status="pending", total_cents=7000)
    refunded = make_order(db, user, status="partially_refunded", total_cents=3000)
    payment_id, _ = make_payment(db, refunded, amount_cents=3000)
    make_refund(db, payment_id, amount_cents=1000)
    make_refund(db, payment_id, amount_cents=500, status="failed")
    make_payment(db, paid, amount_cents=5000)
    make_user(db, email="other@cust.test", name="Someone Else")

    page = service.list_customers(db, q="spender")
    assert [c.email for c in page.items] == ["spender@cust.test"]
    c = page.items[0]
    assert c.orders_count == 3
    assert c.total_spent_cents == 5000 + 3000 - 1000
    assert c.currency == "USD"
    assert [x.email for x in service.list_customers(db, q="Big Spendr").items] == ["spender@cust.test"]
    assert service.list_customers(db, q="%").items == []


def test_customer_list_keyset_and_role_filter(db: Session) -> None:
    ids = [make_user(db, email=f"page{i}@cust-page.test") for i in range(5)]
    seen: list[int] = []
    after = None
    while True:
        page = service.list_customers(db, q="cust-page.test", limit=2, after=after)
        seen.extend(c.id for c in page.items)
        if page.next_cursor is None:
            break
        after = page.next_cursor
    assert seen == sorted(ids, reverse=True)  # same created_at (one transaction): id breaks ties
    admin = make_user(db, role="admin", email="boss@cust-page.test")
    assert [c.id for c in service.list_customers(db, q="cust-page.test", role="admin").items] == [admin]
