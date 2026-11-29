"""The admin dashboard: one call that assembles every metric for a date range.

The SQL (and the definition of each metric) lives in app.repositories.analytics; this module
validates the range, merges the per-day series and derives the ratios."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.errors import AppError
from app.repositories import analytics as repo

CURRENCY = "USD"
DEFAULT_DAYS = 30
MAX_DAYS = 366
TOP_PRODUCTS = 10


@dataclass(frozen=True)
class Day:
    day: date
    orders: int
    gross_cents: int
    refunds_cents: int
    net_cents: int
    cumulative_net_cents: int
    active_subscriptions: int


@dataclass(frozen=True)
class Totals:
    orders: int
    gross_cents: int
    refunds_cents: int
    net_cents: int


@dataclass(frozen=True)
class FunnelStep:
    step: str
    visitors: int
    rate_from_previous: float | None
    rate_from_start: float | None


@dataclass(frozen=True)
class Dashboard:
    start: date
    end: date
    days: list[Day]
    totals: Totals
    mrr: repo.Mrr
    churn: repo.Churn
    churn_rate: float | None
    refunds: repo.RefundTotals
    top_products: list[repo.ProductRevenue]
    funnel: list[FunnelStep]


def resolve_range(start: date | None, end: date | None, *, now: datetime) -> tuple[date, date]:
    """Inclusive UTC dates. Defaults to the last 30 days ending today."""
    end = end or now.date()
    start = start or end - timedelta(days=DEFAULT_DAYS - 1)
    if start > end:
        raise AppError("invalid_range", "'from' must be on or before 'to'", field="from")
    if (end - start).days + 1 > MAX_DAYS:
        raise AppError("range_too_long", f"The range can be at most {MAX_DAYS} days", field="from")
    return start, end


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def funnel_rates(steps: list[tuple[str, int]]) -> list[FunnelStep]:
    first = steps[0][1] if steps else 0
    out: list[FunnelStep] = []
    previous: int | None = None
    for name, visitors in steps:
        out.append(
            FunnelStep(
                step=name,
                visitors=visitors,
                rate_from_previous=None if previous is None else _ratio(visitors, previous),
                rate_from_start=_ratio(visitors, first),
            )
        )
        previous = visitors
    return out


def dashboard(session: Session, *, start: date | None, end: date | None, now: datetime) -> Dashboard:
    start, end = resolve_range(start, end, now=now)
    revenue = repo.revenue_by_day(session, start=start, end=end)
    active = dict(repo.active_subscriptions_by_day(session, start=start, end=end))
    days = [
        Day(r.day, r.orders, r.gross_cents, r.refunds_cents, r.net_cents, r.cumulative_net_cents, active.get(r.day, 0))
        for r in revenue
    ]
    totals = Totals(
        orders=sum(d.orders for d in days),
        gross_cents=sum(d.gross_cents for d in days),
        refunds_cents=sum(d.refunds_cents for d in days),
        net_cents=sum(d.net_cents for d in days),
    )
    churn = repo.churn(session, start=start, end=end)
    return Dashboard(
        start=start,
        end=end,
        days=days,
        totals=totals,
        mrr=repo.current_mrr(session),
        churn=churn,
        churn_rate=_ratio(churn.churned, churn.active_at_start),
        refunds=repo.refund_totals(session, start=start, end=end),
        top_products=repo.top_products(session, start=start, end=end, limit=TOP_PRODUCTS),
        funnel=funnel_rates(repo.funnel(session, start=start, end=end)),
    )
