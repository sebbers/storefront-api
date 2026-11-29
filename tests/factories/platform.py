"""Platform test helpers: catalog and order rows straight in SQL, a statement counter for N+1
guards, and a GraphQL client call."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session

_seq = count(1)
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def make_category(db: Session, *, name: str | None = None, position: int = 0) -> tuple[int, str]:
    n = next(_seq)
    slug = f"cat-{n}"
    cid = db.execute(
        text("INSERT INTO categories (slug, name, position) VALUES (:s, :n, :p) RETURNING id"),
        {"s": slug, "n": name or f"Category {n}", "p": position},
    ).scalar_one()
    return int(cid), slug


def set_category(db: Session, product_id: int, category_id: int) -> None:
    db.execute(text("UPDATE products SET category_id = :c WHERE id = :p"), {"c": category_id, "p": product_id})


def add_image(db: Session, product_id: int, position: int) -> int:
    return int(
        db.execute(
            text("INSERT INTO product_images (product_id, url, alt, position) VALUES (:p, :u, :a, :pos) RETURNING id"),
            {"p": product_id, "u": f"https://img.example.com/{product_id}/{position}.png", "a": "alt", "pos": position},
        ).scalar_one()
    )


def add_price(db: Session, product_id: int, amount_cents: int, *, interval: str | None = None) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO prices (product_id, amount_cents, kind, interval)"
                " VALUES (:p, :a, CASE WHEN CAST(:i AS text) IS NULL THEN 'one_time' ELSE 'recurring' END, :i)"
                " RETURNING id"
            ),
            {"p": product_id, "a": amount_cents, "i": interval},
        ).scalar_one()
    )


def make_order(
    db: Session,
    user_id: int,
    lines: list[tuple[int, str, int, int]],
    *,
    status: str = "paid",
    kind: str = "checkout",
    created_at: datetime | None = None,
) -> tuple[int, str]:
    """`lines` are (product_id, product_name, unit_amount_cents, quantity). No tax, no discount.
    Returns (order_id, number)."""
    subtotal = sum(unit * qty for _, _, unit, qty in lines)
    at = created_at or T0 + timedelta(minutes=next(_seq))
    paid = status in ("paid", "partially_refunded", "refunded")
    row = db.execute(
        text(
            """
            INSERT INTO orders (user_id, kind, status, subtotal_cents, total_cents, paid_at, created_at)
            VALUES (:u, :k, :s, :t, :t, :paid_at, :at) RETURNING id, number
            """
        ),
        {"u": user_id, "k": kind, "s": status, "t": subtotal, "paid_at": at if paid else None, "at": at},
    ).one()
    for product_id, name, unit, qty in lines:
        db.execute(
            text(
                """
                INSERT INTO order_items (order_id, product_id, product_name, price_kind, unit_amount_cents,
                                         quantity, line_total_cents)
                VALUES (:o, :p, :n, 'one_time', :u, :q, :lt)
                """
            ),
            {"o": row.id, "p": product_id, "n": name, "u": unit, "q": qty, "lt": unit * qty},
        )
    return int(row.id), str(row.number)


def make_subscription(
    db: Session, user_id: int, product_id: int, price_id: int, *, status: str = "active", start: datetime = T0
) -> int:
    ended = start + timedelta(days=1) if status == "canceled" else None
    return int(
        db.execute(
            text(
                """
                INSERT INTO subscriptions (user_id, product_id, price_id, status, current_period_start,
                                           current_period_end, anchor_day, ended_at, canceled_at)
                VALUES (:u, :p, :pr, :s, :start, :end, :day, :ended, :ended) RETURNING id
                """
            ),
            {
                "u": user_id,
                "p": product_id,
                "pr": price_id,
                "s": status,
                "start": start,
                "end": start + timedelta(days=30),
                "day": start.day,
                "ended": ended,
            },
        ).scalar_one()
    )


@dataclass
class QueryLog:
    statements: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.statements)

    def selects(self, table: str) -> list[str]:
        """SELECT statements that read `table` (by its FROM/JOIN name)."""
        out = []
        for s in self.statements:
            flat = " ".join(s.split()).lower()
            if flat.startswith(("select", "with")) and (f"from {table} " in f"{flat} " or f"join {table} " in flat):
                out.append(s)
        return out


@contextmanager
def count_queries(db: Session) -> Iterator[QueryLog]:
    """Every statement run on `db`'s connection inside the block (savepoints excluded)."""
    log = QueryLog()
    conn = db.connection()

    def before(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if not statement.lstrip().upper().startswith(("SAVEPOINT", "RELEASE", "ROLLBACK TO")):
            log.statements.append(statement)

    event.listen(conn, "before_cursor_execute", before)
    try:
        yield log
    finally:
        event.remove(conn, "before_cursor_execute", before)


def gql(client: TestClient, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    res = client.post("/graphql", json={"query": query, "variables": variables or {}})
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body
