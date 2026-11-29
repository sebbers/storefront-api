"""Sales tax quoting: the extension point checkout and renewals call.

STUB until the tax track fills it in. The signature is the contract; keep it.
"""

from datetime import datetime

from sqlalchemy.orm import Session

from app.domain.lines import PricedLine, TaxResult, no_tax
from app.schemas.common import Address


def quote_tax(
    session: Session,
    *,
    lines: list[PricedLine],
    line_discounts: list[int],
    address: Address | None,
    now: datetime,
) -> TaxResult:
    """Tax per line on (subtotal - discount), using the rate for the address on `now`'s date."""
    return no_tax(lines)
