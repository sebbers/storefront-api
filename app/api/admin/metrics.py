"""Admin dashboard metrics."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from app.auth.deps import Admin
from app.clock import ClockDep
from app.deps import DB
from app.schemas.analytics import (
    ChurnOut,
    DayMetrics,
    FunnelStep,
    Metrics,
    RefundsOut,
    RevenueTotals,
    TopProduct,
)
from app.schemas.common import ErrorResponse
from app.services import metrics as service

router = APIRouter(prefix="/admin/metrics", tags=["admin", "analytics"])


@router.get("", operation_id="adminGetMetrics", response_model=Metrics, responses={400: {"model": ErrorResponse}})
def get_metrics(
    db: DB,
    admin: Admin,
    clock: ClockDep,
    from_: Annotated[date | None, Query(alias="from", description="First day, inclusive (UTC)")] = None,
    to: Annotated[date | None, Query(description="Last day, inclusive (UTC)")] = None,
) -> Metrics:
    """Revenue and orders by day (empty days are 0), MRR, active subscriptions, churn, refunds,
    top products and the purchase funnel for [from, to]. Defaults to the last 30 days."""
    d = service.dashboard(db, start=from_, end=to, now=clock.now())
    return Metrics(
        from_=d.start,
        to=d.end,
        currency=service.CURRENCY,
        days=[
            DayMetrics(
                day=x.day,
                orders=x.orders,
                gross_cents=x.gross_cents,
                refunds_cents=x.refunds_cents,
                net_cents=x.net_cents,
                cumulative_net_cents=x.cumulative_net_cents,
                active_subscriptions=x.active_subscriptions,
            )
            for x in d.days
        ],
        totals=RevenueTotals(
            orders=d.totals.orders,
            gross_cents=d.totals.gross_cents,
            refunds_cents=d.totals.refunds_cents,
            net_cents=d.totals.net_cents,
        ),
        mrr_cents=d.mrr.mrr_cents,
        active_subscriptions=d.mrr.paying_subscriptions,
        churn=ChurnOut(active_at_start=d.churn.active_at_start, churned=d.churn.churned, rate=d.churn_rate),
        refunds=RefundsOut(count=d.refunds.count, total_cents=d.refunds.total_cents),
        top_products=[
            TopProduct(
                rank=p.rank,
                product_id=p.product_id,
                name=p.name,
                units=p.units,
                orders=p.orders,
                revenue_cents=p.revenue_cents,
            )
            for p in d.top_products
        ],
        funnel=[
            FunnelStep(
                step=f.step,
                visitors=f.visitors,
                rate_from_previous=f.rate_from_previous,
                rate_from_start=f.rate_from_start,
            )
            for f in d.funnel
        ],
    )
