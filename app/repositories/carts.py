"""Carts and cart items. SQL only.

Guest carts are found by the SHA-256 of the `sf_cart` cookie token, user carts by user id
(one open cart per user, enforced by a partial unique index). Items never store an amount:
`list_items` joins the current price row every time, so the cart is always re-priced.
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count

MAX_QUANTITY = 100


@dataclass(frozen=True)
class Cart:
    id: int
    user_id: int | None
    status: str
    discount_code: str | None


@dataclass(frozen=True)
class CartItem:
    id: int
    price_id: int
    quantity: int
    product_id: int
    product_name: str
    product_slug: str
    price_kind: str
    interval: str | None
    interval_count: int
    trial_days: int
    unit_amount_cents: int
    currency: str
    available: bool  # price active and product active
    delivers_license_key: bool
    download_url: str | None = None


@dataclass(frozen=True)
class SellablePrice:
    id: int
    product_id: int


_CART_COLUMNS = "id, user_id, status, discount_code::text AS discount_code"


def _cart(row: Row[Any]) -> Cart:
    return Cart(row.id, row.user_id, row.status, row.discount_code)


def find_open_guest_cart(session: Session, token_hash: bytes) -> Cart | None:
    row = session.execute(
        text(f"SELECT {_CART_COLUMNS} FROM carts WHERE token_hash = :h AND user_id IS NULL AND status = 'open'"),
        {"h": token_hash},
    ).one_or_none()
    return _cart(row) if row is not None else None


def find_open_user_cart(session: Session, user_id: int) -> Cart | None:
    row = session.execute(
        text(f"SELECT {_CART_COLUMNS} FROM carts WHERE user_id = :uid AND status = 'open'"),
        {"uid": user_id},
    ).one_or_none()
    return _cart(row) if row is not None else None


def create_guest_cart(session: Session, token_hash: bytes) -> Cart:
    row = session.execute(
        text(f"INSERT INTO carts (token_hash) VALUES (:h) RETURNING {_CART_COLUMNS}"),
        {"h": token_hash},
    ).one()
    return _cart(row)


def get_or_create_user_cart(session: Session, user_id: int) -> Cart:
    """The user's open cart, created if missing. Safe under concurrency: the partial unique
    index makes a racing insert a no-op, and the SELECT that follows sees the winner's row."""
    session.execute(
        text(
            "INSERT INTO carts (user_id) VALUES (:uid)"
            " ON CONFLICT (user_id) WHERE status = 'open' AND user_id IS NOT NULL DO NOTHING"
        ),
        {"uid": user_id},
    )
    cart = find_open_user_cart(session, user_id)
    assert cart is not None
    return cart


def lock_cart(session: Session, cart_id: int) -> Cart:
    """SELECT ... FOR UPDATE: checkout holds this until it commits, so a second checkout of the
    same cart waits and then sees it converted."""
    row = session.execute(
        text(f"SELECT {_CART_COLUMNS} FROM carts WHERE id = :id FOR UPDATE"),
        {"id": cart_id},
    ).one()
    return _cart(row)


def list_items(session: Session, cart_id: int) -> list[CartItem]:
    rows = session.execute(
        text(
            """
            SELECT ci.id, ci.price_id, ci.quantity, p.id AS product_id, p.name AS product_name,
                   p.slug AS product_slug, pr.kind AS price_kind, pr.interval, pr.interval_count,
                   pr.trial_days, pr.amount_cents, pr.currency,
                   (pr.active AND p.status = 'active') AS available, p.delivers_license_key,
                   p.download_url
              FROM cart_items ci
              JOIN prices pr ON pr.id = ci.price_id
              JOIN products p ON p.id = pr.product_id
             WHERE ci.cart_id = :cart_id
             ORDER BY ci.id
            """
        ),
        {"cart_id": cart_id},
    ).all()
    return [
        CartItem(
            id=r.id,
            price_id=r.price_id,
            quantity=r.quantity,
            product_id=r.product_id,
            product_name=r.product_name,
            product_slug=r.product_slug,
            price_kind=r.price_kind,
            interval=r.interval,
            interval_count=r.interval_count,
            trial_days=r.trial_days,
            unit_amount_cents=int(r.amount_cents),
            currency=r.currency,
            available=bool(r.available),
            delivers_license_key=bool(r.delivers_license_key),
            download_url=r.download_url,
        )
        for r in rows
    ]


def find_sellable_price(session: Session, price_id: int) -> SellablePrice | None:
    """An active price of an active product, the only kind a cart accepts."""
    row = session.execute(
        text(
            "SELECT pr.id, pr.product_id FROM prices pr JOIN products p ON p.id = pr.product_id"
            " WHERE pr.id = :id AND pr.active AND p.status = 'active'"
        ),
        {"id": price_id},
    ).one_or_none()
    return SellablePrice(row.id, row.product_id) if row is not None else None


def item_quantity(session: Session, cart_id: int, price_id: int) -> int:
    q = session.execute(
        text("SELECT quantity FROM cart_items WHERE cart_id = :c AND price_id = :p"),
        {"c": cart_id, "p": price_id},
    ).scalar()
    return int(q or 0)


def add_item(session: Session, cart_id: int, price_id: int, quantity: int) -> int:
    """Insert, or add to the quantity of the line with the same price. Returns the item id."""
    return int(
        session.execute(
            text(
                """
                INSERT INTO cart_items (cart_id, price_id, quantity) VALUES (:c, :p, :q)
                ON CONFLICT (cart_id, price_id)
                DO UPDATE SET quantity = cart_items.quantity + EXCLUDED.quantity
                RETURNING id
                """
            ),
            {"c": cart_id, "p": price_id, "q": quantity},
        ).scalar_one()
    )


def set_item_quantity(session: Session, cart_id: int, item_id: int, quantity: int) -> bool:
    return bool(
        execute_count(
            session,
            text("UPDATE cart_items SET quantity = :q WHERE id = :id AND cart_id = :c"),
            {"q": quantity, "id": item_id, "c": cart_id},
        )
    )


def delete_item(session: Session, cart_id: int, item_id: int) -> bool:
    return bool(
        execute_count(
            session,
            text("DELETE FROM cart_items WHERE id = :id AND cart_id = :c"),
            {"id": item_id, "c": cart_id},
        )
    )


def set_discount_code(session: Session, cart_id: int, code: str | None) -> None:
    session.execute(
        text("UPDATE carts SET discount_code = :code, updated_at = now() WHERE id = :id"),
        {"code": code, "id": cart_id},
    )


def touch(session: Session, cart_id: int) -> None:
    session.execute(text("UPDATE carts SET updated_at = now() WHERE id = :id"), {"id": cart_id})


def mark_converted(session: Session, cart_id: int) -> None:
    session.execute(
        text("UPDATE carts SET status = 'converted', updated_at = now() WHERE id = :id AND status = 'open'"),
        {"id": cart_id},
    )


def adopt_guest_cart(session: Session, cart_id: int, user_id: int) -> None:
    """Hand a guest cart to a user who has no open cart. The token hash is cleared so the old
    cookie no longer reaches it."""
    session.execute(
        text("UPDATE carts SET user_id = :uid, token_hash = NULL, updated_at = now() WHERE id = :id"),
        {"uid": user_id, "id": cart_id},
    )


def merge_items(session: Session, *, from_cart_id: int, into_cart_id: int) -> None:
    """Move every line of one cart into another, summing quantities and capping at 100."""
    session.execute(
        text(
            """
            INSERT INTO cart_items (cart_id, price_id, quantity)
            SELECT :into, price_id, LEAST(quantity, :cap) FROM cart_items WHERE cart_id = :from
            ON CONFLICT (cart_id, price_id)
            DO UPDATE SET quantity = LEAST(cart_items.quantity + EXCLUDED.quantity, :cap)
            """
        ),
        {"into": into_cart_id, "from": from_cart_id, "cap": MAX_QUANTITY},
    )
    session.execute(text("DELETE FROM cart_items WHERE cart_id = :from"), {"from": from_cart_id})


def abandon(session: Session, cart_id: int) -> None:
    session.execute(
        text("UPDATE carts SET status = 'abandoned', updated_at = now() WHERE id = :id"),
        {"id": cart_id},
    )
