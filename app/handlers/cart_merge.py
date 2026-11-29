"""Guest-to-user cart merge on login (event "user.logged_in", payload user_id, cart_token)."""

from typing import Any

from sqlalchemy.orm import Session

from app.events import on
from app.services.cart import merge_guest_cart


@on("user.logged_in")
def merge_cart_on_login(session: Session, user_id: int, cart_token: str | None = None, **_: Any) -> None:
    if cart_token:
        merge_guest_cart(session, user_id=user_id, guest_token=cart_token)
