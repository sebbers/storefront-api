"""Quote and one-time checkout (SPEC "Core flows: One-time checkout").

POST /checkout, in order:

1. Idempotency: `idempotency.begin` (scoped to the user). A completed key replays the stored
   response; a retry after a failure that happened past step 2 resumes at step 3, and so does
   a retry after a process that died outright, once its lease on the key has run out.
2. ONE transaction: lock the cart (FOR UPDATE), re-price it from active prices, re-validate
   the discount, quote tax, insert the pending order and its item snapshots (C9), mark the
   cart converted, checkpoint the order id on the idempotency key. COMMIT. A $0 order is
   paid and fulfilled right here instead, with no payment intent (mode "none"). A total the
   provider can't charge (1 cent up to its minimum) is refused before anything is written.
3. Outside any transaction: create the provider customer if the user has none (idempotency
   key "customer:<user_id>"), then the PaymentIntent (idempotency key "order:<order_id>:pi",
   mode "payment"). A $0 order with a free-trial line still needs the card for the charge at
   trial end: it stays pending and gets a SetupIntent instead ("order:<order_id>:seti", mode
   "setup"); setup_intent.succeeded saves the card and pays it. Every key is derived from our
   own rows, so any retry gets the same objects back (C2).
4. ONE transaction: insert the payments row, store the response on the idempotency key. If
   our lease on the key was lost meanwhile, roll back and answer request_in_progress.

A retry that resumes or replays an order which was canceled since (its intent canceled, or
its free trial expired) gets 409 order_canceled rather than a client_secret that can never
be confirmed.

A free-trial order whose SetupIntent is never confirmed would stay pending forever: the
`checkout_expire_setups` job cancels it after SETUP_EXPIRES_AFTER. A card confirmed after
that is flagged by the webhook (setup_after_cancel) instead of starting the trial.

The provider is never called while a database transaction holds row locks.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.auth.sessions import CurrentUser
from app.domain import order_state, payment_state
from app.domain.lines import DiscountResult, TaxResult
from app.domain.pricing import OrderTotals, price_lines
from app.errors import AppError, Conflict, NotFound
from app.payments.provider import PaymentProvider, ProviderError
from app.repositories import carts as carts_repo
from app.repositories import license_keys as license_keys_repo
from app.repositories import orders as orders_repo
from app.repositories import payments as payments_repo
from app.repositories import refunds as refunds_repo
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
class Deliverable:
    """What a product delivers, snapshotted onto its order item at checkout (C9)."""

    delivers_license_key: bool
    download_url: str | None


@dataclass(frozen=True)
class Quote:
    totals: OrderTotals
    discount: DiscountResult | None
    tax: TaxResult
    deliverables: dict[int, Deliverable]  # price_id -> what its product delivers
    # A recurring line that will be charged later (a free trial, or a $0 first period): the
    # card must be collected now even when nothing is charged today.
    collects_card_later: bool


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
    deliverables = {i.price_id: Deliverable(i.delivers_license_key, i.download_url) for i in items}
    later = any(i.price_kind == "recurring" and i.unit_amount_cents > 0 for i in items)
    return Quote(price_lines(lines, discount, tax_result), discount, tax_result, deliverables, later)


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
        number = begun.body.get("order_number")
        replayed = orders_repo.find_for_user(session, str(number), user.id) if number else None
        if replayed is not None and replayed.status == "canceled" and begun.body.get("client_secret"):
            # Its intent was canceled, or its free trial expired: the stored client_secret
            # could never be confirmed.
            raise Conflict("order_canceled", "This order was canceled: start a new checkout")
        return CheckoutResult(begun.status_code, _with_mode(begun.body), replayed=True)

    try:
        if begun.checkpoint and begun.checkpoint.get("order_id"):
            order = orders_repo.get(session, int(begun.checkpoint["order_id"]))
            assert order is not None
            log.info("checkout.resumed", order_id=order.id, status=order.status)
            if order.status == "canceled":
                # Its intent was canceled: a client_secret for it could never be confirmed.
                raise Conflict("order_canceled", "This order was canceled: start a new checkout")
        else:
            order = _create_order(session, user, started=begun, address=address, now=now)
            if order.status == "paid":  # $0 and no card needed: paid and fulfilled already
                body = _response(order, mode="none", client_secret=None)
                _complete(session, begun, body)
                session.commit()
                return CheckoutResult(201, body)
        mode = _mode(session, order)
        if mode == "setup":
            client_secret: str | None = _start_setup(session, provider, order, user)
        elif mode == "payment":
            client_secret = _start_payment(session, provider, order, user)
        else:
            client_secret = None
        body = _response(order, mode=mode, client_secret=client_secret)
        _complete(session, begun, body)
        session.commit()
        return CheckoutResult(201, body)
    except BaseException:
        idempotency.abandon(session, begun)
        raise


def _complete(session: Session, started: idempotency.Started, body: dict[str, Any]) -> None:
    """Store the response on the key. If another request took the key over meanwhile (our
    lease ran out), that request owns the response: roll back and tell the client to retry,
    exactly as save_checkpoint does. The retry replays the new holder's response."""
    if not idempotency.complete(session, started, 201, body):
        log.warning("checkout.lease_lost", record_id=started.record_id)
        raise Conflict("request_in_progress", "A request with this Idempotency-Key is still in progress")


CheckoutMode = Literal["payment", "setup", "none"]


def _mode(session: Session, order: Order) -> CheckoutMode:
    """payment: confirm a PaymentIntent. setup: nothing is charged today but a recurring line
    will be (a free trial), so collect the card with a SetupIntent. none: a $0 order that was
    paid at once."""
    if order.total_cents > 0:
        return "payment"
    if order.status == "pending":
        return "setup"  # a $0 order is left pending only when it needs a card
    if any(i.price_kind == "recurring" for i in orders_repo.items(session, order.id)):
        return "setup"
    return "none"


def _with_mode(body: dict[str, Any]) -> dict[str, Any]:
    """Responses stored before `mode` existed: infer it."""
    if "mode" in body:
        return body
    return {**body, "mode": "payment" if body.get("client_secret") else "none"}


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
        # One item per line, quantity N gets N license keys at fulfilment.
        deliverable = q.deliverables.get(line.price_id, Deliverable(False, None))
        orders_repo.insert_item(
            session,
            order.id,
            line,
            tax_jurisdiction=q.tax.jurisdiction,
            delivers_license_key=deliverable.delivers_license_key,
            download_url=deliverable.download_url,
        )
    carts_repo.mark_converted(session, cart.id)
    idempotency.save_checkpoint(session, started, {"order_id": order.id}, now=now)
    log.info("checkout.order_created", order_id=order.id, total_cents=order.total_cents)

    if order.total_cents == 0 and not q.collects_card_later:
        locked = orders_repo.lock(session, order.id)
        assert locked is not None
        fulfilment.mark_order_paid(session, locked, now=now, payment_id=None)
        order = orders_repo.get(session, order.id) or order
    else:
        # A $0 order with a trial stays pending until setup_intent.succeeded saves the card.
        session.commit()
    return order


def _customer_id(session: Session, provider: PaymentProvider, user: CurrentUser) -> str:
    """The user's provider customer, created once (idempotency key "customer:<user_id>").
    Called outside any transaction that holds locks."""
    contact = orders_repo.contact(session, user.id)
    session.commit()  # release the snapshot before calling out
    if contact.stripe_customer_id:
        return contact.stripe_customer_id
    created = provider.create_customer(email=contact.email, name=contact.name, idempotency_key=f"customer:{user.id}")
    customer_id = payments_repo.set_customer_id(session, user.id, created)
    session.commit()
    return customer_id


def _start_payment(session: Session, provider: PaymentProvider, order: Order, user: CurrentUser) -> str:
    has_recurring = any(i.price_kind == "recurring" for i in orders_repo.items(session, order.id))
    try:
        customer_id = _customer_id(session, provider, user)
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


def _start_setup(session: Session, provider: PaymentProvider, order: Order, user: CurrentUser) -> str:
    """Nothing to charge today, but the card must be saved for the charge at trial end. The
    SetupIntent's idempotency key is derived from the order ("order:<id>:seti"), so a retry
    gets the same one; the setup_intent.succeeded webhook saves the card and pays the order."""
    try:
        customer_id = _customer_id(session, provider, user)
        setup = provider.create_setup_intent(
            customer_id=customer_id,
            idempotency_key=setup_intent_key(order.id),
            metadata={"order_id": str(order.id), "order_number": order.number},
        )
    except ProviderError as exc:
        log.warning("checkout.provider_error", order_id=order.id, code=exc.code)
        raise AppError("payment_provider_error", "The payment provider couldn't start the payment", status=502) from exc
    # Kept so that expiring the abandoned order can cancel the SetupIntent too.
    orders_repo.set_setup_intent(session, order.id, setup.id)
    log.info("checkout.setup_intent", order_id=order.id, setup_intent_id=setup.id)
    return setup.client_secret


def setup_intent_key(order_id: int) -> str:
    return f"order:{order_id}:seti"


def _response(order: Order, *, mode: CheckoutMode, client_secret: str | None) -> dict[str, Any]:
    return {
        "order_number": order.number,
        "status": order.status,
        "mode": mode,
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
    refunds: list[refunds_repo.Refund]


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
    payments = payments_repo.for_order(session, order.id)
    return OrderDetail(order, items, payments, keys, deliver, pending, refunds_repo.for_order(session, order.id))


# --- abandoned free-trial checkouts -----------------------------------------------------------

SETUP_EXPIRES_AFTER = timedelta(hours=24)
# The expiry window plus Stripe's three days of webhook retries: a confirmed SetupIntent whose
# order is still unpaid after this lost its webhook for good.
SETUP_REVIEW_AFTER = SETUP_EXPIRES_AFTER + timedelta(days=3)
SETUP_REVIEW_REASON = "setup_succeeded_without_webhook"
EXPIRE_BATCH = 100

SetupOutcome = Literal["settled", "confirmed", "retry"]


def expire_abandoned_setups(session: Session, *, now: datetime, provider: PaymentProvider | None = None) -> int:
    """Cancel pending $0 trial orders whose card was never collected (the `checkout_expire_setups`
    job), and their SetupIntents at the provider, so the stale client_secret can't be confirmed
    any more.

    The SetupIntent is canceled FIRST, outside any transaction. If the provider says it can't
    be (setup_intent_unexpected_state), its status says why: already canceled (an earlier run
    canceled it and then failed before the order, or someone canceled it at the provider)
    counts as done; anything else (succeeded: the customer confirmed it, maybe moments ago,
    and its setup_intent.succeeded webhook is on the way or delayed) leaves the order pending
    for that webhook to pay: the customer completed checkout and gets their trial. Only once
    the SetupIntent is canceled (or the provider doesn't know it) is the order locked,
    re-checked (a webhook may have paid it meanwhile) and canceled. Any other provider error
    leaves the order for the next run.

    A confirmed SetupIntent whose webhook still hasn't paid the order once it is
    SETUP_REVIEW_AFTER old (Stripe stops retrying a webhook after three days) never will: the
    order is flagged order.needs_review (reason setup_succeeded_without_webhook) for a person
    to settle, and later runs skip it, so it doesn't cost two provider calls on every run
    forever.

    Orders are paged by id, and a run walks every page: orders it has to leave pending don't
    take up a batch that newer abandoned orders then never get into. Commits."""
    canceled = 0
    after_id = 0
    while True:
        page = orders_repo.abandoned_setup_orders(
            session,
            before=now - SETUP_EXPIRES_AFTER,
            limit=EXPIRE_BATCH,
            after_id=after_id,
            skip_review_reason=SETUP_REVIEW_REASON,
        )
        for order_id in page:
            if _expire_abandoned_setup(session, order_id, now=now, provider=provider):
                canceled += 1
        if len(page) < EXPIRE_BATCH:
            break
        after_id = page[-1]
    session.commit()
    return canceled


def _settle_setup_intent(provider: PaymentProvider, order_id: int, setup_id: str) -> SetupOutcome:
    """Cancel the SetupIntent at the provider. "settled" when it is canceled (now or already)
    or the provider doesn't know it; "confirmed" when the customer confirmed it (its webhook
    pays the order); "retry" when the provider couldn't say (try again next run)."""
    try:
        provider.cancel_setup_intent(setup_id)
        return "settled"
    except ProviderError as exc:
        code = exc.code
    if code == "resource_missing":
        return "settled"
    if code == "setup_intent_unexpected_state":
        try:
            status = provider.get_setup_intent_status(setup_id)
        except ProviderError as exc:
            if exc.code == "resource_missing":
                return "settled"
            log.warning("checkout.setup_status_unknown", order_id=order_id, setup_intent_id=setup_id, code=exc.code)
            return "retry"
        if status == "canceled":
            return "settled"
        log.info("checkout.setup_cancel_refused", order_id=order_id, setup_intent_id=setup_id, code=code, status=status)
        return "confirmed" if status == "succeeded" else "retry"
    log.warning("checkout.setup_cancel_refused", order_id=order_id, setup_intent_id=setup_id, code=code)
    return "retry"


def _flag_missing_setup_webhook(session: Session, order_id: int, setup_id: str, *, now: datetime) -> None:
    """The SetupIntent succeeded long enough ago that its webhook isn't coming: flag the order
    (once; abandoned_setup_orders skips flagged orders) for a person to settle."""
    order = orders_repo.lock(session, order_id)
    if (
        order is None
        or order.status != "pending"
        or order.created_at > now - SETUP_REVIEW_AFTER
        or orders_repo.flagged_for_review(session, order.id, reason=SETUP_REVIEW_REASON)
    ):
        session.commit()
        return
    audit.record(
        session,
        action="order.needs_review",
        entity_type="order",
        entity_id=order.id,
        after={"reason": SETUP_REVIEW_REASON, "setup_intent_id": setup_id, "status": order.status},
    )
    session.commit()
    log.error("order.needs_review", order_id=order.id, reason=SETUP_REVIEW_REASON, setup_intent_id=setup_id)


def _expire_abandoned_setup(
    session: Session, order_id: int, *, now: datetime, provider: PaymentProvider | None
) -> bool:
    setup_id = orders_repo.setup_intent_id(session, order_id)
    session.commit()  # no transaction while calling the provider
    if provider is not None and setup_id:
        outcome = _settle_setup_intent(provider, order_id, setup_id)
        if outcome == "confirmed":
            _flag_missing_setup_webhook(session, order_id, setup_id, now=now)
        if outcome != "settled":
            return False
    order = orders_repo.lock(session, order_id)
    if order is None or order.status != "pending" or order.total_cents != 0:
        session.commit()
        return False
    new_status = order_state.next_status("pending", "cancel")
    orders_repo.set_status(session, order.id, new_status, paid_at=None, now=now)
    audit.record(
        session,
        action=f"order.{new_status}",
        entity_type="order",
        entity_id=order.id,
        before={"status": "pending"},
        after={
            "status": new_status,
            "reason": "setup_abandoned",
            "setup_intent_key": setup_intent_key(order.id),
            "setup_intent_id": setup_id,
        },
    )
    session.commit()
    log.info("checkout.setup_expired", order_id=order.id, setup_intent_id=setup_id)
    return True
