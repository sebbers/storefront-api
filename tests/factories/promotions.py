"""Promotions test helpers: discounts, product scopes, redeem codes, admin login."""

import uuid
from datetime import UTC, datetime
from itertools import count
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import login, make_user

_seq = count(1)


def make_discount(
    db: Session,
    *,
    code: str | None = None,
    kind: str = "percent",
    percent_off: int | None = None,
    amount_off_cents: int | None = None,
    product_ids: list[int] | None = None,
    **fields: Any,
) -> int:
    """Insert a discount directly. Defaults to 10% off everything, active, unlimited."""
    if kind == "percent" and percent_off is None:
        percent_off = 10
    if kind == "amount" and amount_off_cents is None:
        amount_off_cents = 500
    values: dict[str, Any] = {
        "code": code or f"CODE{next(_seq)}",
        "kind": kind,
        "percent_off": percent_off,
        "amount_off_cents": amount_off_cents,
        **fields,
    }
    columns = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    discount_id = int(
        db.execute(text(f"INSERT INTO discounts ({columns}) VALUES ({params}) RETURNING id"), values).scalar_one()
    )
    for pid in product_ids or []:
        db.execute(
            text("INSERT INTO discount_products (discount_id, product_id) VALUES (:d, :p)"),
            {"d": discount_id, "p": pid},
        )
    return discount_id


def discount_row(db: Session, discount_id: int) -> Any:
    return db.execute(text("SELECT * FROM discounts WHERE id = :id"), {"id": discount_id}).one()


def make_order(db: Session, user_id: int, *, discount_id: int | None = None, total_cents: int = 1000) -> int:
    """A bare pending checkout order (no items), for redemption bookkeeping tests."""
    return int(
        db.execute(
            text(
                "INSERT INTO orders (user_id, kind, subtotal_cents, total_cents, discount_id)"
                " VALUES (:u, 'checkout', :t, :t, :d) RETURNING id"
            ),
            {"u": user_id, "t": total_cents, "d": discount_id},
        ).scalar_one()
    )


def make_redeem_code(db: Session, price_id: int, *, code: str | None = None, batch: str = "test-batch") -> str:
    from app.services.redemptions import generate_code

    code = code or generate_code()
    db.execute(
        text("INSERT INTO redeem_codes (code, price_id, batch) VALUES (:c, :p, :b)"),
        {"c": code, "p": price_id, "b": batch},
    )
    return code


def login_admin(client: TestClient, db: Session) -> int:
    admin = make_user(db, role="admin")
    login(client, db, admin)
    return admin


def audit_rows(db: Session, action: str) -> list[Any]:
    return list(db.execute(text("SELECT * FROM audit_log WHERE action = :a ORDER BY id"), {"a": action}).all())


def idem_key() -> str:
    return f"redeem-{uuid.uuid4().hex}"


NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
