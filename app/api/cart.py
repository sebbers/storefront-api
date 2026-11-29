"""Public cart: GET /cart, items, discount code. Guests are identified by the sf_cart cookie."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Response

from app.auth.deps import OptionalUser
from app.clock import ClockDep
from app.config import get_settings
from app.deps import DB
from app.ratelimit import rate_limit
from app.schemas.cart import CartDiscountError, CartItemIn, CartItemOut, CartItemUpdate, CartOut, DiscountCodeIn
from app.schemas.common import ErrorResponse
from app.services import cart as cart_service
from app.services.cart import CART_COOKIE, CartIdentity, CartView

router = APIRouter(prefix="/cart", tags=["cart"])

COOKIE_MAX_AGE = int(timedelta(days=30).total_seconds())
ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


def cart_identity(
    user: OptionalUser, sf_cart: Annotated[str | None, Cookie(include_in_schema=False)] = None
) -> CartIdentity:
    """The logged-in user's cart, else the guest cart named by the cookie."""
    if user is not None:
        return CartIdentity(user_id=user.id, guest_token=None)
    return CartIdentity(user_id=None, guest_token=sf_cart)


CartIdent = Annotated[CartIdentity, Depends(cart_identity)]


def set_cart_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        CART_COOKIE,
        token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=get_settings().session_cookie_secure,
        path="/",
    )


def cart_out(view: CartView) -> CartOut:
    return CartOut(
        items=[
            CartItemOut(
                id=line.item.id,
                price_id=line.item.price_id,
                product_id=line.item.product_id,
                product_name=line.item.product_name,
                product_slug=line.item.product_slug,
                price_kind=line.item.price_kind,
                interval=line.item.interval,
                interval_count=line.item.interval_count,
                trial_days=line.item.trial_days,
                quantity=line.item.quantity,
                unit_amount_cents=line.item.unit_amount_cents,
                subtotal_cents=line.subtotal_cents,
                discount_cents=line.discount_cents,
                line_total_cents=line.line_total_cents,
                available=line.item.available,
            )
            for line in view.lines
        ],
        item_count=sum(line.item.quantity for line in view.lines if line.item.available),
        subtotal_cents=view.subtotal_cents,
        discount_cents=view.discount_cents,
        total_cents=view.total_cents,
        currency=view.currency,
        discount_code=view.discount_code,
        discount_error=CartDiscountError(code=view.discount_error.code, message=view.discount_error.message)
        if view.discount_error
        else None,
    )


@router.get("", operation_id="getCart", response_model=CartOut)
def get_cart(db: DB, ident: CartIdent, clock: ClockDep) -> CartOut:
    """The current cart, priced from current active prices. An empty cart if there is none."""
    return cart_out(cart_service.get_cart(db, ident, now=clock.now()))


@router.post("/items", operation_id="addCartItem", response_model=CartOut, responses=ERRORS)
def add_item(body: CartItemIn, db: DB, ident: CartIdent, clock: ClockDep, response: Response) -> CartOut:
    """Add a price to the cart; adding a price already in the cart adds to its quantity.
    Creates the guest cart (and sets the sf_cart cookie) on a guest's first add."""
    change = cart_service.add_item(db, ident, price_id=body.price_id, quantity=body.quantity, now=clock.now())
    if change.new_guest_token:
        set_cart_cookie(response, change.new_guest_token)
    return cart_out(change.view)


@router.patch("/items/{item_id}", operation_id="updateCartItem", response_model=CartOut, responses=ERRORS)
def update_item(item_id: int, body: CartItemUpdate, db: DB, ident: CartIdent, clock: ClockDep) -> CartOut:
    return cart_out(cart_service.update_item(db, ident, item_id=item_id, quantity=body.quantity, now=clock.now()))


@router.delete("/items/{item_id}", operation_id="removeCartItem", response_model=CartOut, responses=ERRORS)
def remove_item(item_id: int, db: DB, ident: CartIdent, clock: ClockDep) -> CartOut:
    return cart_out(cart_service.remove_item(db, ident, item_id=item_id, now=clock.now()))


@router.post(
    "/discount",
    operation_id="applyCartDiscount",
    response_model=CartOut,
    responses=ERRORS,
    dependencies=[rate_limit("cart_discount", 20, 60)],
)
def apply_discount(body: DiscountCodeIn, db: DB, ident: CartIdent, clock: ClockDep) -> CartOut:
    """Apply a code and return the re-priced cart, or a specific error code
    (discount_not_found, discount_expired, discount_minimum_not_met, ...) with field "code"."""
    return cart_out(cart_service.apply_discount(db, ident, code=body.code.strip(), now=clock.now()))


@router.delete("/discount", operation_id="removeCartDiscount", response_model=CartOut)
def remove_discount(db: DB, ident: CartIdent, clock: ClockDep) -> CartOut:
    return cart_out(cart_service.remove_discount(db, ident, now=clock.now()))
