"""Discount evaluation and redemption (the extension point checkout calls), and the admin
use cases behind /admin/discounts.

evaluate_discount and record_redemption keep the signatures cart, checkout and fulfilment were
written against. Fulfilment imports this module, so it must never import fulfilment.

Redemption (SPEC "Discount limits", C5), when the order is paid, in that transaction:

1. INSERT the discount_redemptions row ON CONFLICT (discount_id, order_id) DO NOTHING. No row
   means this order already redeemed it (a replayed webhook): done, nothing counted twice.
2. The conditional UPDATE takes one slot under the cap. Two orders paying for the last slot
   at the same moment queue on the discount's row lock; the second re-checks the condition
   against the committed count and matches nothing.
   Before step 1 the discount row is locked (SELECT ... FOR UPDATE), so redemptions of one
   discount are serialized and the per-customer count in step 1b sees committed rivals.
1b. If per_customer_limit is set and this user's redemptions for other orders already reach
   it (two pending orders from one customer, both validated at checkout, then both paid),
   the order isn't counted: audit note discount.customer_limit_reached, False.
3. If the cap was already reached, the row from step 1 is removed again, an audit note
   (discount.cap_reached) is written and False is returned. The order stays paid: a paid
   order never fails.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit
from app.domain import discounts as rules
from app.domain.lines import DiscountResult, PricedLine
from app.errors import AppError, Conflict, NotFound
from app.repositories import discounts as repo
from app.repositories.discounts import Discount, Redemption

log = structlog.get_logger()

MESSAGES: dict[rules.Reason, tuple[str, str]] = {
    "inactive": ("discount_inactive", "That discount code is no longer active"),
    "not_started": ("discount_not_started", "That discount code isn't valid yet"),
    "expired": ("discount_expired", "That discount code has expired"),
    "not_applicable": ("discount_not_applicable", "That discount code doesn't apply to anything in your cart"),
    "minimum_not_met": ("discount_minimum_not_met", "Your cart doesn't reach the minimum for that discount code"),
    "limit_reached": ("discount_limit_reached", "That discount code has been used up"),
    "customer_limit_reached": (
        "discount_customer_limit_reached",
        "You've already used that discount code as many times as allowed",
    ),
}

MAX_CODE_LENGTH = 64


def _not_found() -> AppError:
    return AppError("discount_not_found", "That discount code doesn't exist", field="code")


def to_rule(d: Discount, product_ids: frozenset[int]) -> rules.DiscountRule:
    return rules.DiscountRule(
        id=d.id,
        code=d.code,
        kind=d.kind,  # type: ignore[arg-type]
        percent_off=d.percent_off,
        amount_off_cents=d.amount_off_cents,
        active=d.active,
        starts_at=d.starts_at,
        ends_at=d.ends_at,
        min_subtotal_cents=d.min_subtotal_cents,
        product_ids=product_ids,
        max_redemptions=d.max_redemptions,
        redemption_count=d.redemption_count,
        per_customer_limit=d.per_customer_limit,
    )


def evaluate_discount(
    session: Session, *, code: str, user_id: int | None, lines: list[PricedLine], now: datetime
) -> DiscountResult:
    """Check eligibility (active, dates, minimum, product scope, per-customer limit, cap) and
    allocate the discount across lines. Raise AppError with a specific code
    (discount_not_found, discount_inactive, discount_not_started, discount_expired,
    discount_not_applicable, discount_minimum_not_met, discount_limit_reached,
    discount_customer_limit_reached) and field="code" when it doesn't apply."""
    code = (code or "").strip()
    if not code or len(code) > MAX_CODE_LENGTH:
        raise _not_found()
    found = repo.find_by_code(session, code)
    if found is None:
        raise _not_found()
    rule = to_rule(found, repo.product_ids(session, found.id))
    used = 0
    if user_id is not None and found.per_customer_limit is not None:
        used = repo.customer_redemptions(session, found.id, user_id)
    try:
        line_discounts = rules.evaluate(rule, lines, now=now, customer_redemptions=used)
    except rules.DiscountIneligible as exc:
        error_code, message = MESSAGES[exc.reason]
        raise AppError(error_code, message, field="code") from exc
    return DiscountResult(discount_id=found.id, code=found.code, line_discounts=line_discounts)


def record_redemption(session: Session, *, discount_id: int, user_id: int, order_id: int) -> bool:
    """Called when the order is paid, in that transaction. Claims one redemption with a
    conditional UPDATE (C5) and re-checks the per-customer limit. Returns False if the cap or
    the customer's limit was already reached; the order stays paid either way (never fail a
    paid order). Idempotent per order."""
    # Serialize every redemption of this discount on its row lock. The per-customer count below
    # is a new statement, so under READ COMMITTED it sees a competing payment's committed row.
    found = repo.lock_for_redemption(session, discount_id)
    if found is None:  # orders.discount_id is a foreign key; kept for safety
        log.warning("discount.redemption_missing_discount", discount_id=discount_id, order_id=order_id)
        return False
    if not repo.insert_redemption(session, discount_id=discount_id, user_id=user_id, order_id=order_id):
        log.info("discount.redemption_already_recorded", discount_id=discount_id, order_id=order_id)
        return True
    limit = found.per_customer_limit
    if (
        limit is not None
        and repo.customer_redemptions(session, discount_id, user_id, excluding_order=order_id) >= limit
    ):
        _not_redeemed(
            session,
            action="discount.customer_limit_reached",
            discount_id=discount_id,
            user_id=user_id,
            order_id=order_id,
            note="Order paid after the customer had used the discount as many times as allowed;"
            " redemption not recorded",
        )
        return False
    if repo.claim_slot(session, discount_id, order_id=order_id):
        log.info("discount.redeemed", discount_id=discount_id, order_id=order_id, user_id=user_id)
        return True
    _not_redeemed(
        session,
        action="discount.cap_reached",
        discount_id=discount_id,
        user_id=user_id,
        order_id=order_id,
        note="Order paid after the discount's redemption cap was reached; redemption not recorded",
    )
    return False


def _not_redeemed(session: Session, *, action: str, discount_id: int, user_id: int, order_id: int, note: str) -> None:
    repo.delete_redemption(session, discount_id=discount_id, order_id=order_id)
    audit.record(
        session,
        action=action,
        entity_type="order",
        entity_id=order_id,
        after={"discount_id": discount_id, "user_id": user_id, "note": note},
    )
    log.warning(action, discount_id=discount_id, order_id=order_id, user_id=user_id)


# ---------------------------------------------------------------- admin


@dataclass(frozen=True)
class DiscountView:
    discount: Discount
    product_ids: list[int]


DEFAULTS: dict[str, Any] = {
    "percent_off": None,
    "amount_off_cents": None,
    "starts_at": None,
    "ends_at": None,
    "max_redemptions": None,
    "per_customer_limit": None,
    "min_subtotal_cents": 0,
    "duration": "once",
    "duration_periods": None,
    "active": True,
}


def _validate(fields: dict[str, Any], redemption_count: int) -> None:
    definition = rules.DiscountDefinition(
        kind=fields["kind"],
        percent_off=fields["percent_off"],
        amount_off_cents=fields["amount_off_cents"],
        starts_at=fields["starts_at"],
        ends_at=fields["ends_at"],
        max_redemptions=fields["max_redemptions"],
        redemption_count=redemption_count,
        per_customer_limit=fields["per_customer_limit"],
        min_subtotal_cents=fields["min_subtotal_cents"],
        duration=fields["duration"],
        duration_periods=fields["duration_periods"],
    )
    try:
        rules.check_definition(definition)
    except rules.DefinitionError as exc:
        raise AppError("invalid_discount", exc.message, field=exc.field, status=422) from exc


def _code_taken() -> Conflict:
    return Conflict("discount_code_taken", "Another discount already uses that code")


def _snapshot(d: Discount) -> dict[str, Any]:
    return {k: getattr(d, k) for k in (*repo.EDITABLE, "redemption_count")}


def _view(session: Session, d: Discount) -> DiscountView:
    return DiscountView(d, sorted(repo.product_ids(session, d.id)))


def get_discount(session: Session, discount_id: int) -> DiscountView:
    d = repo.get(session, discount_id)
    if d is None:
        raise NotFound("discount")
    return _view(session, d)


def list_discounts(
    session: Session, *, q: str | None, active: bool | None, after_id: int | None, limit: int
) -> list[DiscountView]:
    rows = repo.list_discounts(session, q=q, active=active, after_id=after_id, limit=limit)
    scopes = repo.product_ids_for(session, [d.id for d in rows])
    return [DiscountView(d, scopes.get(d.id, [])) for d in rows]


def _check_products(session: Session, product_ids: list[int]) -> list[int]:
    ids = sorted(set(product_ids))
    missing = set(ids) - repo.existing_products(session, ids)
    if missing:
        raise AppError("product_not_found", f"No product with id {min(missing)}", field="product_ids", status=422)
    return ids


def create_discount(
    session: Session, fields: dict[str, Any], *, product_ids: list[int], actor_id: int | None, now: datetime
) -> DiscountView:
    values = {**DEFAULTS, **fields}
    values["code"] = values["code"].strip()
    _validate(values, 0)
    ids = _check_products(session, product_ids)
    if repo.code_taken(session, values["code"]):
        raise _code_taken()
    try:
        with session.begin_nested():
            d = repo.insert(session, values, now=now)
    except IntegrityError as exc:  # a concurrent create took the code
        raise _code_taken() from exc
    repo.set_products(session, d.id, ids)
    audit.record(
        session,
        action="discount.created",
        entity_type="discount",
        entity_id=d.id,
        actor_id=actor_id,
        after={**_snapshot(d), "product_ids": ids},
    )
    session.commit()
    return DiscountView(d, ids)


def update_discount(
    session: Session, discount_id: int, changes: dict[str, Any], *, actor_id: int | None, now: datetime
) -> DiscountView:
    """Partial update: only the given fields change. Switching kind clears the other kind's
    amount, and leaving 'repeating' clears duration_periods, unless the request sets them."""
    current = repo.lock(session, discount_id)
    if current is None:
        raise NotFound("discount")
    before = _snapshot(current)
    merged = {**{k: before[k] for k in repo.EDITABLE}, **changes}
    if "kind" in changes and changes["kind"] != current.kind:
        other = "amount_off_cents" if changes["kind"] == "percent" else "percent_off"
        if other not in changes:
            merged[other] = None
    if "duration" in changes and changes["duration"] != "repeating" and "duration_periods" not in changes:
        merged["duration_periods"] = None
    merged["code"] = merged["code"].strip()
    _validate(merged, current.redemption_count)
    if merged["code"] != current.code and repo.code_taken(session, merged["code"], exclude_id=discount_id):
        raise _code_taken()
    written = {k: merged[k] for k in repo.EDITABLE if merged[k] != before[k]}
    if not written:
        session.commit()  # release the row lock
        return _view(session, current)
    try:
        with session.begin_nested():
            updated = repo.update(session, discount_id, written, now=now)
    except IntegrityError as exc:  # a concurrent change took the code
        raise _code_taken() from exc
    assert updated is not None
    audit.record(
        session,
        action="discount.updated",
        entity_type="discount",
        entity_id=discount_id,
        actor_id=actor_id,
        before={k: before[k] for k in written},
        after={k: getattr(updated, k) for k in written},
    )
    session.commit()
    return _view(session, updated)


def set_products(session: Session, discount_id: int, product_ids: list[int], *, actor_id: int | None) -> DiscountView:
    """Replace the product scope; an empty list makes the discount apply to everything."""
    current = repo.lock(session, discount_id)
    if current is None:
        raise NotFound("discount")
    ids = _check_products(session, product_ids)
    before = sorted(repo.product_ids(session, discount_id))
    if before != ids:
        repo.set_products(session, discount_id, ids)
        audit.record(
            session,
            action="discount.products_set",
            entity_type="discount",
            entity_id=discount_id,
            actor_id=actor_id,
            before={"product_ids": before},
            after={"product_ids": ids},
        )
    session.commit()
    return DiscountView(current, ids)


def deactivate_discount(session: Session, discount_id: int, *, actor_id: int | None, now: datetime) -> DiscountView:
    """Idempotent: an inactive discount stays as it is and no audit row is written."""
    current = repo.lock(session, discount_id)
    if current is None:
        raise NotFound("discount")
    if not current.active:
        session.commit()  # release the row lock
        return _view(session, current)
    updated = repo.deactivate(session, discount_id, now=now)
    assert updated is not None
    audit.record(
        session,
        action="discount.deactivated",
        entity_type="discount",
        entity_id=discount_id,
        actor_id=actor_id,
        before={"active": True},
        after={"active": False},
    )
    session.commit()
    return _view(session, updated)


def delete_discount(session: Session, discount_id: int, *, actor_id: int | None) -> None:
    """Only a discount nothing points at (no order, subscription or redemption); otherwise
    409 discount_in_use: deactivate it instead."""
    current = repo.lock(session, discount_id)
    if current is None:
        raise NotFound("discount")
    in_use = Conflict("discount_in_use", "This discount has been used: deactivate it instead of deleting it")
    if repo.is_referenced(session, discount_id):
        raise in_use
    snapshot = {**_snapshot(current), "product_ids": sorted(repo.product_ids(session, discount_id))}
    try:
        with session.begin_nested():
            repo.delete(session, discount_id)
    except IntegrityError as exc:  # an order took it between the check and the delete
        raise in_use from exc
    audit.record(
        session,
        action="discount.deleted",
        entity_type="discount",
        entity_id=discount_id,
        actor_id=actor_id,
        before=snapshot,
    )
    session.commit()


def list_redemptions(session: Session, discount_id: int, *, after_id: int | None, limit: int) -> list[Redemption]:
    if repo.get(session, discount_id) is None:
        raise NotFound("discount")
    return repo.list_redemptions(session, discount_id, after_id=after_id, limit=limit)
