"""Single-use redeem codes (SPEC "Redeem codes"): customers redeem, admins generate batches.

POST /account/redeem, with an Idempotency-Key:

1. `idempotency.begin` (scoped to the user): a completed key replays the stored response.
2. ONE transaction: claim the code with one conditional UPDATE (redeemed_at IS NULL). Zero
   rows means it was redeemed already (409 code_already_redeemed) or never existed (404
   code_not_found). Then create the 0-total `redemption` order with its item snapshot, link
   the code to it, and pay it with fulfilment.mark_order_paid (payment_id None), which
   assigns license keys, emits order.paid (the subscriptions track starts a subscription for
   a recurring price) and enqueues the receipt. Store the response on the idempotency key.
   COMMIT. Any failure rolls the claim back with everything else, so the code stays usable.

   For a recurring price, the already_subscribed check runs under an advisory lock per
   (user, product), so two codes for one product redeemed at once can't both pass it, and a
   subscriptions_one_live violation raised while paying (a checkout for that product paid at
   the same moment) is reported as the same 409 instead of a 500.

Codes are 16 Crockford base32 characters from `secrets` (80 bits), shown in groups of four:
ABCD-EFGH-JKMN-PQRS. Input is forgiving the Crockford way: case, spaces and dashes don't
matter, and O/I/L read as 0/1/1.
"""

import csv
import io
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.auth.sessions import CurrentUser
from app.domain.pricing import OrderTotals
from app.errors import AppError, Conflict, NotFound
from app.repositories import orders as orders_repo
from app.repositories import redeem_codes as repo
from app.repositories.redeem_codes import RedeemCode
from app.services import fulfilment, idempotency

log = structlog.get_logger()

ENDPOINT = "POST /account/redeem"
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O, U
CODE_LENGTH = 16
GROUP = 4
MAX_BATCH = 10_000
_READ_AS = {"O": "0", "I": "1", "L": "1"}


# ---------------------------------------------------------------- codes


def generate_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
    return format_code(raw)


def format_code(raw: str) -> str:
    return "-".join(raw[i : i + GROUP] for i in range(0, len(raw), GROUP))


def normalize_code(value: str) -> str | None:
    """The canonical grouped form of what a customer typed, or None if it can't be a code."""
    chars = [_READ_AS.get(c, c) for c in value.upper() if c not in " -\t\n\r"]
    if len(chars) != CODE_LENGTH or any(c not in ALPHABET for c in chars):
        return None
    return format_code("".join(chars))


# ---------------------------------------------------------------- redeem


@dataclass(frozen=True)
class RedeemResult:
    status_code: int
    body: dict[str, Any]  # the RedeemOut fields, as stored on the idempotency key
    replayed: bool = False


def _code_not_found() -> AppError:
    return AppError("code_not_found", "That code doesn't exist", field="code", status=404)


def redeem(
    session: Session, user: CurrentUser, *, code: str, idempotency_key: str | None, now: datetime
) -> RedeemResult:
    key = idempotency.validate_key(idempotency_key)
    canonical = normalize_code(code)
    begun = idempotency.begin(
        session,
        scope=f"user:{user.id}",
        user_id=user.id,
        endpoint=ENDPOINT,
        key=key,
        req_hash=idempotency.request_hash({"code": canonical or code.strip().upper()}),
        now=now,
    )
    if isinstance(begun, idempotency.Replay):
        return RedeemResult(begun.status_code, begun.body, replayed=True)
    try:
        body = _redeem(session, user, canonical, now=now)
        idempotency.complete(session, begun, 201, body)
        session.commit()
        return RedeemResult(201, body)
    except BaseException:
        idempotency.abandon(session, begun)
        raise


def _redeem(session: Session, user: CurrentUser, code: str | None, *, now: datetime) -> dict[str, Any]:
    if code is None:
        raise _code_not_found()
    claimed = repo.claim(session, code, user_id=user.id, now=now)
    if claimed is None:
        if repo.exists(session, code):
            raise Conflict("code_already_redeemed", "That code has already been redeemed", field="code")
        raise _code_not_found()
    price = repo.code_price(session, claimed.price_id)
    assert price is not None  # redeem_codes.price_id is a foreign key
    already_subscribed = Conflict(
        "already_subscribed",
        f"You already have a subscription to {price.product_name}; this code is still unused",
        field="code",
    )
    if price.price_kind == "recurring":
        repo.lock_subscription_slot(session, user.id, price.product_id)
        if repo.has_live_subscription(session, user.id, price.product_id):
            raise already_subscribed

    order = orders_repo.insert_order(
        session,
        user_id=user.id,
        kind="redemption",
        totals=OrderTotals(
            lines=(), subtotal_cents=0, discount_cents=0, tax_cents=0, total_cents=0, currency=price.currency
        ),
        cart_id=None,
        discount_id=None,
        billing_address=None,
        tax_detail=None,
    )
    repo.insert_redemption_item(session, order.id, price)
    repo.link_order(session, claimed.id, order.id)
    locked = orders_repo.lock(session, order.id)
    assert locked is not None
    try:
        # A checkout for the same product paid at this moment can still start the subscription
        # first (it doesn't take our advisory lock); the order.paid subscriber's insert then
        # violates subscriptions_one_live. Map that to the same 409; the caller rolls back.
        with session.begin_nested():
            fulfilment.mark_order_paid(session, locked, now=now, payment_id=None)
    except IntegrityError as exc:
        if _constraint(exc) == "subscriptions_one_live":
            raise already_subscribed from exc
        raise
    paid = orders_repo.get(session, order.id) or locked
    audit.record(
        session,
        action="redeem_code.redeemed",
        entity_type="redeem_code",
        entity_id=claimed.id,
        actor_id=user.id or None,
        before={"redeemed_at": None},
        after={
            "redeemed_by": user.id,
            "redeemed_at": claimed.redeemed_at,
            "order_id": order.id,
            "order_number": order.number,
            "price_id": price.price_id,
            "batch": claimed.batch,
        },
    )
    log.info("redeem_code.redeemed", code_id=claimed.id, order_id=order.id, user_id=user.id)
    return {
        "code": claimed.code,
        "order_number": paid.number,
        "order_status": paid.status,
        "product_id": price.product_id,
        "product_name": price.product_name,
        "price_id": price.price_id,
        "price_kind": price.price_kind,
        "redeemed_at": claimed.redeemed_at.isoformat(),
    }


def _constraint(exc: IntegrityError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


# ---------------------------------------------------------------- admin


@dataclass(frozen=True)
class Batch:
    batch: str
    price_id: int
    product_name: str
    codes: list[str]


def create_batch(
    session: Session, *, price_id: int, count: int, batch: str, actor_id: int | None, now: datetime
) -> Batch:
    batch = batch.strip()
    if not batch:
        raise AppError("invalid_request", "batch can't be blank", field="batch", status=422)
    if not 1 <= count <= MAX_BATCH:
        raise AppError("invalid_request", f"count must be between 1 and {MAX_BATCH}", field="count", status=422)
    price = repo.code_price(session, price_id)
    if price is None or not price.active or price.product_status == "archived":
        raise AppError("price_not_available", "That price isn't available", field="price_id", status=422)
    repo.lock_batch(session, batch)
    others = [p for p in repo.batch_price_ids(session, batch) if p != price_id]
    if others:
        raise Conflict("batch_price_mismatch", f"Batch {batch!r} already holds codes for another price", field="batch")
    codes: list[str] = []
    while len(codes) < count:  # a collision (2^-80 per pair) just draws again
        wanted = {generate_code() for _ in range(count - len(codes))}
        codes.extend(repo.insert_codes(session, sorted(wanted), price_id=price_id, batch=batch, now=now))
    audit.record(
        session,
        action="redeem_codes.batch_created",
        entity_type="price",
        entity_id=price_id,
        actor_id=actor_id,
        after={"batch": batch, "price_id": price_id, "count": len(codes)},
    )
    session.commit()
    log.info("redeem_codes.batch_created", batch=batch, price_id=price_id, count=len(codes))
    return Batch(batch, price_id, price.product_name, codes)


def list_codes(
    session: Session, *, batch: str | None, redeemed: bool | None, after_id: int | None, limit: int
) -> list[RedeemCode]:
    return repo.list_codes(session, batch=batch, redeemed=redeemed, after_id=after_id, limit=limit)


CSV_HEADER = [
    "code",
    "batch",
    "price_id",
    "product_name",
    "status",
    "redeemed_at",
    "redeemed_by_email",
    "order_number",
    "created_at",
]


def _cell(value: object) -> str:
    """Neutralize spreadsheet formulas (CSV injection): a cell starting with = + - @ or a
    control character is prefixed with a quote."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def export_csv(session: Session, *, batch: str, actor_id: int | None) -> str:
    codes = repo.batch_codes(session, batch)
    if not codes:
        raise NotFound("batch")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)
    for c in codes:
        writer.writerow(
            [
                _cell(v)
                for v in (
                    c.code,
                    c.batch,
                    c.price_id,
                    c.product_name,
                    "redeemed" if c.redeemed_at else "available",
                    c.redeemed_at.isoformat() if c.redeemed_at else "",
                    c.redeemed_by_email,
                    c.order_number,
                    c.created_at.isoformat(),
                )
            ]
        )
    audit.record(
        session,
        action="redeem_codes.exported",
        entity_type="price",
        entity_id=codes[0].price_id,
        actor_id=actor_id,
        after={"batch": batch, "count": len(codes)},
    )
    session.commit()
    return out.getvalue()
