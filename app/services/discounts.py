"""Discount evaluation and redemption: the extension point checkout calls.

STUB until the promotions track fills it in. The signatures are the contract; keep them.
"""

from datetime import datetime

from sqlalchemy.orm import Session

from app.domain.lines import DiscountResult, PricedLine
from app.errors import AppError


def evaluate_discount(
    session: Session, *, code: str, user_id: int | None, lines: list[PricedLine], now: datetime
) -> DiscountResult:
    """Check eligibility (active, dates, minimum, product scope, per-customer limit, cap) and
    allocate the discount across lines. Raise AppError with a specific code
    (discount_not_found, discount_expired, discount_minimum_not_met, discount_not_applicable,
    discount_limit_reached) and field="code" when it doesn't apply."""
    raise AppError("discount_not_found", "That discount code doesn't exist", field="code")


def record_redemption(session: Session, *, discount_id: int, user_id: int, order_id: int) -> bool:
    """Called when the order is paid, in that transaction. Claims one redemption with a
    conditional UPDATE (C5). Returns False if the cap was already reached; the order stays
    paid either way (never fail a paid order)."""
    return True
