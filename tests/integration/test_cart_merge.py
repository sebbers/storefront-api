"""Guest-to-user cart merge on the "user.logged_in" event."""

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.tokens import hash_token, new_token
from app.events import emit, subscribers
from app.handlers.cart_merge import merge_cart_on_login
from app.repositories import carts as carts_repo
from tests.factories import make_product, make_user


def guest_cart(db: Session, *lines: tuple[int, int]) -> tuple[str, int]:
    token, digest = new_token()
    cart = carts_repo.create_guest_cart(db, digest)
    for price_id, qty in lines:
        carts_repo.add_item(db, cart.id, price_id, qty)
    return token, cart.id


def items(db: Session, cart_id: int) -> dict[int, int]:
    rows = db.execute(text("SELECT price_id, quantity FROM cart_items WHERE cart_id = :c"), {"c": cart_id}).all()
    return {r.price_id: r.quantity for r in rows}


def test_subscribed_to_login_event() -> None:
    assert merge_cart_on_login in subscribers("user.logged_in")


def test_guest_cart_adopted_when_user_has_none(db: Session) -> None:
    user = make_user(db)
    _, price = make_product(db)
    token, cart_id = guest_cart(db, (price, 2))
    emit(db, "user.logged_in", user_id=user, cart_token=token, visitor_id=None)
    cart = carts_repo.find_open_user_cart(db, user)
    assert cart is not None and cart.id == cart_id
    assert items(db, cart_id) == {price: 2}
    # The old cookie no longer reaches the cart.
    assert carts_repo.find_open_guest_cart(db, hash_token(token)) is None


def test_merge_sums_quantities_and_caps_at_100(db: Session) -> None:
    user = make_user(db)
    _, a = make_product(db)
    _, b = make_product(db)
    _, c = make_product(db)
    user_cart = carts_repo.get_or_create_user_cart(db, user)
    carts_repo.add_item(db, user_cart.id, a, 1)
    carts_repo.add_item(db, user_cart.id, b, 70)
    token, guest_id = guest_cart(db, (a, 2), (b, 50), (c, 3))

    emit(db, "user.logged_in", user_id=user, cart_token=token, visitor_id=None)

    assert items(db, user_cart.id) == {a: 3, b: 100, c: 3}
    status = db.execute(text("SELECT status FROM carts WHERE id = :id"), {"id": guest_id}).scalar_one()
    assert status == "abandoned" and items(db, guest_id) == {}


def test_guest_discount_code_carried_over(db: Session) -> None:
    user = make_user(db)
    _, a = make_product(db)
    user_cart = carts_repo.get_or_create_user_cart(db, user)
    token, guest_id = guest_cart(db, (a, 1))
    carts_repo.set_discount_code(db, guest_id, "WELCOME")
    emit(db, "user.logged_in", user_id=user, cart_token=token, visitor_id=None)
    cart = carts_repo.find_open_user_cart(db, user)
    assert cart is not None and cart.id == user_cart.id and cart.discount_code == "WELCOME"


def test_no_token_or_unknown_token_is_a_no_op(db: Session) -> None:
    user = make_user(db)
    emit(db, "user.logged_in", user_id=user, cart_token=None, visitor_id=None)
    emit(db, "user.logged_in", user_id=user, cart_token="not-a-real-token", visitor_id=None)
    assert carts_repo.find_open_user_cart(db, user) is None


def test_converted_guest_cart_is_not_merged(db: Session) -> None:
    user = make_user(db)
    _, a = make_product(db)
    token, guest_id = guest_cart(db, (a, 1))
    carts_repo.mark_converted(db, guest_id)
    emit(db, "user.logged_in", user_id=user, cart_token=token, visitor_id=None)
    assert carts_repo.find_open_user_cart(db, user) is None
