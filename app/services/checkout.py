"""Quote and one-time checkout (SPEC "Core flows: One-time checkout").

POST /checkout, in order:

1. Idempotency: `idempotency.begin` (scoped to the user). A completed key replays the stored
   response; a retry after a failure that happened past step 2 resumes at step 3, and so does
   a retry after a process that died outright, once its lease on the key has run out.
2. ONE transaction: lock the cart (FOR UPDATE), re-price it from active prices, re-validate
   the discount, quote tax, insert the pending order and its item snapshots (C9), mark the
   cart converted, checkpoint the order id on the idempotency key. COMMIT. A $0 order is
   paid and fulfilled right here instead, with no payment intent. A total the provider can't
   charge (1 cent up to its minimum) is refused before anything is written.
3. Outside any transaction: create the provider customer if the user has none (idempotency
   key "customer:<user_id>"), then the PaymentIntent (idempotency key "order:<order_id>:pi").
   Both keys are derived from our own rows, so any retry gets the same objects back (C2).
4. ONE transaction: insert the payments row, store the response on the idempotency key.

The provider is never called while a database transaction holds row locks.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.orm import Session

from app.auth.sessions import CurrentUser
from app.domain import order_state, payment_state
from app.domain.lines import DiscountResult, TaxResult
from app.domain.pricing import OrderTotals, price_lines, split_units
from app.errors import AppError, Conflict, NotFound
from app.payments.provider import PaymentProvider, ProviderError
from app.repositories import carts as carts_repo
from app.repositories import license_keys as license_keys_repo
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.repositories.carts import Cart
from app.repositories.orders import Order
from app.schemas.common import Address
from app.services import fulfilment, idempotency, tax
from app.services.cart import CartIdentity, find_cart, price_cart, to_priced_line

log = structlog.get_logger()

ENDPOINT = "POST /checkout"

# The smallest charge the card networks (and Stripe) accept, per currency, in minor units. An
# order between 1 cent and this can never get a PaymentIntent, so it is refused before the cart
# is converted rather than left pending with no way to pay it.
MINIMUM_CHARGE_CENTS: dict[str, int] = {"USD": 50, "EUR": 50, "CAD": 50, "AUD": 50, "GBP": 30}
DEFAULT_MINIMUM_CHARGE_CENTS = 50


def check_chargeable(total_cents: int, currency: str) -> None:
    """$0 is fine (paid without a payment); anything else must reach the provider's minimum."""
    minimum = MINIMUM_CHARGE_CENTS.get(currency.upper(), DEFAULT_MINIMUM_CHARGE_CENTS)
    if 0 < total_cents < minimum:
        raise AppError(
            "amount_below_minimum",
            f"The order total must be $0 or at least {minimum} cents ({currency.upper()}) to be paid by card",
            status=400,
        )


@dataclass(frozen=True)
class Quote:
    totals: OrderTotals
    discount: DiscountResult | None
    tax: TaxResult
    license_product_ids: frozenset[int]


@dataclass(frozen=True)
class CheckoutResult:
    status_code: int
    body: dict[str, Any]  # the CheckoutOut fields, as stored on the idempotency key
    replayed: bool = False


def _quote_cart(session: Session, cart: Cart | None, *, user_id: int | None, address: Address, now: datetime) -> Quote:
    _, untaxed, discount, items = price_cart(session, cart, user_id=user_id, now=now, strict_discount=True)
    unavailable = [i for i in items if not i.available]
    if unavailable:
        raise Conflict(
            "cart_item_unavailable",
            f"{unavailable[0].product_name} is no longer available: remove it to continue",
        )
    if not untaxed.lines:
        raise AppError("cart_empty", "Your cart is empty")
    lines = [to_priced_line(i) for i in items]
    line_discounts = discount.line_discounts if discount is not None else [0] * len(lines)
    tax_result = tax.quote_tax(session, lines=lines, line_discounts=line_discounts, address=address, now=now)
    keyed = frozenset(i.product_id for i in items if i.delivers_license_key)
    return Quote(price_lines(lines, discount, tax_result), discount, tax_result, keyed)


def quote(session: Session, ident: CartIdentity, *, address: Address, now: datetime) -> Quote:
    """Subtotal, discount, tax and total per line and overall. Reads only."""
    return _quote_cart(session, find_cart(session, ident), user_id=ident.user_id, address=address, now=now)


def create_checkout(
    session: Session,
    provider: PaymentProvider,
    user: CurrentUser,
    *,
    idempotency_key: str | None,
    address: Address,
    now: datetime,
) -> CheckoutResult:
    key = idempotency.validate_key(idempotency_key)
    begun = idempotency.begin(
        session,
        scope=f"user:{user.id}",
        user_id=user.id,
        endpoint=ENDPOINT,
        key=key,
        req_hash=idempotency.request_hash({"billing_address": address.model_dump()}),
        now=now,
    )
    if isinstance(begun, idempotency.Replay):
        return CheckoutResult(begun.status_code, begun.body, replayed=True)

    try:
        if begun.checkpoint and begun.checkpoint.get("order_id"):
            order = orders_repo.get(session, int(begun.checkpoint["order_id"]))
            assert order is not None
            log.info("checkout.resumed", order_id=order.id)
        else:
            order = _create_order(session, user, started=begun, address=address, now=now)
            if order.status == "paid":  # $0: paid and fulfilled in the order transaction
                body = _response(order, client_secret=None)
                idempotency.complete(session, begun, 201, body)
                session.commit()
                return CheckoutResult(201, body)
        client_secret = _start_payment(session, provider, order, user)
        body = _response(order, client_secret=client_secret)
        idempotency.complete(session, begun, 201, body)
        session.commit()
        return CheckoutResult(201, body)
    except BaseException:
        idempotency.abandon(session, begun)
        raise


def _create_order(
    session: Session, user: CurrentUser, *, started: idempotency.Started, address: Address, now: datetime
) -> Order:
    cart = carts_repo.find_open_user_cart(session, user.id)
    if cart is None:
        raise AppError("cart_empty", "Your cart is empty")
    cart = carts_repo.lock_cart(session, cart.id)
    if cart.status != "open":  # another checkout converted it while we waited for the lock
        raise AppError("cart_empty", "Your cart is empty")
    q = _quote_cart(session, cart, user_id=user.id, address=address, now=now)
    check_chargeable(q.totals.total_cents, q.totals.currency)

    order = orders_repo.insert_order(
        session,
        user_id=user.id,
        kind="checkout",
        totals=q.totals,
        cart_id=cart.id,
        discount_id=q.discount.discount_id if q.discount is not None else None,
        billing_address=address.model_dump(),
        tax_detail={"jurisdiction": q.tax.jurisdiction, **q.tax.detail} if q.tax.jurisdiction or q.tax.detail else None,
    )
    for line in q.totals.lines:
        # One license key per order item (license_keys.order_item_id is UNIQUE), so N seats
        # of a key-delivering product become N items of quantity 1.
        parts = split_units(line) if line.product_id in q.license_product_ids else [line]
        for part in parts:
            orders_repo.insert_item(session, order.id, part, tax_jurisdiction=q.tax.jurisdiction)
    carts_repo.mark_converted(session, cart.id)
    idempotency.save_checkpoint(session, started, {"order_id": order.id}, now=now)
    log.info("checkout.order_created", order_id=order.id, total_cents=order.total_cents)

    if order.total_cents == 0:
        locked = orders_repo.lock(session, order.id)
        assert locked is not None
        fulfilment.mark_order_paid(session, locked, now=now, payment_id=None)
        order = orders_repo.get(session, order.id) or order
    else:
        session.commit()
    return order


def _start_payment(session: Session, provider: PaymentProvider, order: Order, user: CurrentUser) -> str:
    contact = orders_repo.contact(session, user.id)
    has_recurring = any(i.price_kind == "recurring" for i in orders_repo.items(session, order.id))
    session.commit()  # release the snapshot before calling out
    try:
        customer_id = contact.stripe_customer_id
        if not customer_id:
            created = provider.create_customer(
                email=contact.email, name=contact.name, idempotency_key=f"customer:{user.id}"
            )
            customer_id = payments_repo.set_customer_id(session, user.id, created)
            session.commit()
        intent = provider.create_payment_intent(
            amount_cents=order.total_cents,
            currency=order.currency,
            customer_id=customer_id,
            idempotency_key=f"order:{order.id}:pi",
            metadata={"order_id": str(order.id), "order_number": order.number},
            save_payment_method=has_recurring,
        )
    except ProviderError as exc:
        log.warning("checkout.provider_error", order_id=order.id, code=exc.code)
        raise AppError("payment_provider_error", "The payment provider couldn't start the payment", status=502) from exc
    payments_repo.insert(
        session,
        order_id=order.id,
        provider=provider.name,
        provider_payment_id=intent.id,
        amount_cents=order.total_cents,
        currency=order.currency,
        status=payment_state.from_intent_status(intent.status),
    )
    return intent.client_secret


def _response(order: Order, *, client_secret: str | None) -> dict[str, Any]:
    return {
        "order_number": order.number,
        "status": order.status,
        "client_secret": client_secret,
        "total_cents": order.total_cents,
        "currency": order.currency,
    }


def order_status(session: Session, user_id: int, number: str) -> Order:
    order = orders_repo.find_for_user(session, number, user_id)
    if order is None:
        raise NotFound("order")
    return order


# --- Account: order history ------------------------------------------------------------------


@dataclass(frozen=True)
class OrderDetail:
    order: Order
    items: list[orders_repo.OrderItem]
    payments: list[payments_repo.Payment]
    keys: dict[int, list[str]]  # order_item_id -> keys; empty unless the order is paid
    show_deliverables: bool
    keys_pending: bool


def list_orders(
    session: Session, user_id: int, *, limit: int, after: tuple[datetime, int] | None
) -> list[orders_repo.OrderSummary]:
    return orders_repo.list_for_user(session, user_id, limit=limit, after=after)


def order_detail(session: Session, user_id: int, number: str) -> OrderDetail:
    """Items, totals and payments. License keys and download links only once the order is paid
    (and not after a full refund, which revokes the keys)."""
    order = order_status(session, user_id, number)
    items = orders_repo.items(session, order.id)
    deliver = order_state.is_paid(order.status)  # type: ignore[arg-type]
    keys: dict[int, list[str]] = {}
    if deliver:
        for k in license_keys_repo.for_order(session, order.id):
            keys.setdefault(k.order_item_id, []).append(k.key)
    pending = deliver and any(i.delivers_license_key and len(keys.get(i.id, [])) < i.quantity for i in items)
    return OrderDetail(order, items, payments_repo.for_order(session, order.id), keys, deliver, pending)
