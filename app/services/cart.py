"""Cart use cases: guest and user carts, re-priced on every read.

A cart is identified by the logged-in user (one open cart per user) or, for guests, by the
`sf_cart` cookie: a random token whose SHA-256 is stored in carts.token_hash. Guest carts are
created on the first add, never on a read. On login the guest cart merges into the user's
(handlers/cart_merge.py).

Amounts are never stored on cart items. Every response is priced from the current price rows;
an item whose price was deactivated (or whose product was archived) is shown as unavailable
and left out of the totals.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.auth.tokens import hash_token, new_token
from app.domain.lines import DiscountResult, PricedLine
from app.domain.pricing import OrderTotals, due_today, price_lines
from app.errors import AppError, NotFound
from app.repositories import carts as carts_repo
from app.repositories.carts import MAX_QUANTITY, Cart, CartItem
from app.services import discounts

CART_COOKIE = "sf_cart"


@dataclass(frozen=True)
class CartIdentity:
    user_id: int | None
    guest_token: str | None


@dataclass(frozen=True)
class CartLine:
    item: CartItem
    subtotal_cents: int
    discount_cents: int
    line_total_cents: int


@dataclass(frozen=True)
class DiscountError:
    code: str
    message: str


@dataclass(frozen=True)
class CartView:
    cart_id: int | None
    lines: list[CartLine]
    subtotal_cents: int
    discount_cents: int
    total_cents: int
    currency: str
    discount_code: str | None
    discount_error: DiscountError | None


@dataclass(frozen=True)
class CartChange:
    view: CartView
    new_guest_token: str | None  # set when this request created a guest cart: send the cookie


def to_priced_line(item: CartItem) -> PricedLine:
    """The cart item as charged today: a recurring line in a free trial is $0 (pricing.due_today);
    the cart still shows its catalog unit price and trial_days."""
    return due_today(
        PricedLine(
            price_id=item.price_id,
            product_id=item.product_id,
            product_name=item.product_name,
            price_kind=item.price_kind,  # type: ignore[arg-type]
            unit_amount_cents=item.unit_amount_cents,
            quantity=item.quantity,
            interval=item.interval,
            interval_count=item.interval_count,
            trial_days=item.trial_days,
        )
    )


def find_cart(session: Session, ident: CartIdentity) -> Cart | None:
    if ident.user_id is not None:
        return carts_repo.find_open_user_cart(session, ident.user_id)
    if ident.guest_token:
        return carts_repo.find_open_guest_cart(session, hash_token(ident.guest_token))
    return None


def _find_or_create(session: Session, ident: CartIdentity) -> tuple[Cart, str | None]:
    if ident.user_id is not None:
        return carts_repo.get_or_create_user_cart(session, ident.user_id), None
    cart = find_cart(session, ident)
    if cart is not None:
        return cart, None
    token, digest = new_token()
    return carts_repo.create_guest_cart(session, digest), token


def price_cart(
    session: Session, cart: Cart | None, *, user_id: int | None, now: datetime, strict_discount: bool = False
) -> tuple[CartView, OrderTotals, DiscountResult | None, list[CartItem]]:
    """Re-price a cart from current prices. With strict_discount, an invalid stored code raises
    (checkout); otherwise the error is reported on the view and the code ignored (cart page)."""
    items = carts_repo.list_items(session, cart.id) if cart is not None else []
    available = [i for i in items if i.available]
    lines = [to_priced_line(i) for i in available]

    discount: DiscountResult | None = None
    discount_error: DiscountError | None = None
    if cart is not None and cart.discount_code and lines:
        try:
            discount = discounts.evaluate_discount(
                session, code=cart.discount_code, user_id=user_id, lines=lines, now=now
            )
        except AppError as exc:
            if strict_discount:
                raise
            discount_error = DiscountError(exc.code, exc.message)
    totals = price_lines(lines, discount)

    by_item = {i.id: lt for i, lt in zip(available, totals.lines, strict=True)}
    view_lines = []
    for item in items:
        lt = by_item.get(item.id)
        subtotal = lt.subtotal_cents if lt else item.unit_amount_cents * item.quantity
        view_lines.append(
            CartLine(
                item=item,
                subtotal_cents=subtotal,
                discount_cents=lt.discount_cents if lt else 0,
                line_total_cents=lt.line_total_cents if lt else subtotal,
            )
        )
    view = CartView(
        cart_id=cart.id if cart is not None else None,
        lines=view_lines,
        subtotal_cents=totals.subtotal_cents,
        discount_cents=totals.discount_cents,
        total_cents=totals.total_cents,
        currency=totals.currency,
        discount_code=cart.discount_code if cart is not None and discount is not None else None,
        discount_error=discount_error,
    )
    return view, totals, discount, items


def get_cart(session: Session, ident: CartIdentity, *, now: datetime) -> CartView:
    cart = find_cart(session, ident)
    view, *_ = price_cart(session, cart, user_id=ident.user_id, now=now)
    return view


def _require_cart(session: Session, ident: CartIdentity) -> Cart:
    cart = find_cart(session, ident)
    if cart is None:
        raise NotFound("cart_item")
    return cart


def add_item(session: Session, ident: CartIdentity, *, price_id: int, quantity: int, now: datetime) -> CartChange:
    if carts_repo.find_sellable_price(session, price_id) is None:
        raise AppError("price_not_available", "That price isn't available", field="price_id")
    cart, token = _find_or_create(session, ident)
    if carts_repo.item_quantity(session, cart.id, price_id) + quantity > MAX_QUANTITY:
        raise AppError("quantity_too_large", f"At most {MAX_QUANTITY} of one item per cart", field="quantity")
    carts_repo.add_item(session, cart.id, price_id, quantity)
    carts_repo.touch(session, cart.id)
    session.commit()
    view, *_ = price_cart(session, cart, user_id=ident.user_id, now=now)
    return CartChange(view, token)


def update_item(session: Session, ident: CartIdentity, *, item_id: int, quantity: int, now: datetime) -> CartView:
    cart = _require_cart(session, ident)
    if not carts_repo.set_item_quantity(session, cart.id, item_id, quantity):
        raise NotFound("cart_item")
    carts_repo.touch(session, cart.id)
    session.commit()
    view, *_ = price_cart(session, cart, user_id=ident.user_id, now=now)
    return view


def remove_item(session: Session, ident: CartIdentity, *, item_id: int, now: datetime) -> CartView:
    cart = _require_cart(session, ident)
    if not carts_repo.delete_item(session, cart.id, item_id):
        raise NotFound("cart_item")
    carts_repo.touch(session, cart.id)
    session.commit()
    view, *_ = price_cart(session, cart, user_id=ident.user_id, now=now)
    return view


def apply_discount(session: Session, ident: CartIdentity, *, code: str, now: datetime) -> CartView:
    """Validate the code against the current cart (errors surface as-is, e.g.
    discount_not_found) and store it on the cart."""
    cart = find_cart(session, ident)
    items = carts_repo.list_items(session, cart.id) if cart is not None else []
    lines = [to_priced_line(i) for i in items if i.available]
    if cart is None or not lines:
        raise AppError("cart_empty", "Add something to your cart first")
    result = discounts.evaluate_discount(session, code=code, user_id=ident.user_id, lines=lines, now=now)
    carts_repo.set_discount_code(session, cart.id, result.code or code)
    session.commit()
    view, *_ = price_cart(session, find_cart(session, ident), user_id=ident.user_id, now=now)
    return view


def remove_discount(session: Session, ident: CartIdentity, *, now: datetime) -> CartView:
    cart = find_cart(session, ident)
    if cart is not None:
        carts_repo.set_discount_code(session, cart.id, None)
        session.commit()
        cart = find_cart(session, ident)
    view, *_ = price_cart(session, cart, user_id=ident.user_id, now=now)
    return view


def merge_guest_cart(session: Session, *, user_id: int, guest_token: str) -> None:
    """Fold a guest cart into the user's open cart (quantities summed, capped at 100). Runs in
    the login transaction (an event subscriber), so it doesn't commit."""
    guest = carts_repo.find_open_guest_cart(session, hash_token(guest_token))
    if guest is None:
        return
    guest = carts_repo.lock_cart(session, guest.id)
    if guest.status != "open" or guest.user_id is not None:
        return
    existing = carts_repo.find_open_user_cart(session, user_id)
    if existing is None:
        carts_repo.adopt_guest_cart(session, guest.id, user_id)
        return
    carts_repo.merge_items(session, from_cart_id=guest.id, into_cart_id=existing.id)
    if guest.discount_code and not existing.discount_code:
        carts_repo.set_discount_code(session, existing.id, guest.discount_code)
    carts_repo.touch(session, existing.id)
    carts_repo.abandon(session, guest.id)
