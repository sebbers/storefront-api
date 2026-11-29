"""The customer's usage this month and what it will cost (before tax)."""

from fastapi import APIRouter

from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.schemas.common import ErrorResponse
from app.schemas.usage import AccountUsageOut, MeterUsageOut, TierChargeOut, TierOut
from app.services import usage as service

router = APIRouter(prefix="/account/usage", tags=["account", "usage"])


@router.get(
    "",
    operation_id="getAccountUsage",
    response_model=AccountUsageOut,
    responses={401: {"model": ErrorResponse}},
)
def get_usage(db: DB, user: User, clock: ClockDep) -> AccountUsageOut:
    """The current billing period (calendar month, UTC): per meter, the billable quantity so
    far and the estimated charge from its tiers. The invoice run prices the same events the
    same way once the month is over."""
    est = service.current_usage(db, user.id, now=clock.now())
    return AccountUsageOut(
        period=est.period.label(),
        period_start=est.period.start,
        period_end=est.period.end,
        currency=service.CURRENCY,
        estimated_cents=est.estimated_cents,
        meters=[
            MeterUsageOut(
                meter_key=m.meter.key,
                meter_name=m.meter.name,
                product_name=m.meter.product_name,
                unit=m.meter.unit,
                aggregation=m.aggregation,
                quantity=m.quantity,
                events=m.totals.events,
                estimated_cents=m.amount.amount_cents,
                tiers=[TierOut(up_to=c.up_to, unit_cents=c.unit_cents) for c in m.amount.tiers],
                breakdown=[TierChargeOut.model_validate(c) for c in m.amount.detail_json()],
            )
            for m in est.meters
        ],
    )
