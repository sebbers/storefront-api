"""API shapes for tracking events, experiments and the admin metrics dashboard.

Money is integer cents plus a currency. Rates and statistics (conversion rate, p-value) are
floats: they are ratios, never amounts."""

import json
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

# ---------- Events ----------

PublicEventName = Literal["page_view", "product_view", "add_to_cart", "checkout_started", "pricing_view", "signup"]
MAX_PROPERTIES_BYTES = 4096
MAX_BATCH = 50


class EventIn(BaseModel):
    """A client-side event. order_paid is not accepted here: the server records it when an
    order is actually paid."""

    name: PublicEventName
    properties: dict[str, Any] = Field(default_factory=dict)

    @field_validator("properties")
    @classmethod
    def _small(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value)) > MAX_PROPERTIES_BYTES:
            raise ValueError(f"properties must serialize to at most {MAX_PROPERTIES_BYTES} bytes")
        return value


class EventBatchIn(BaseModel):
    events: list[EventIn] = Field(min_length=1, max_length=MAX_BATCH)


_MINTED = (
    "True when the request had no valid sf_vid cookie, so the API minted one and set it on this response. The"
    " frontend middleware is supposed to set sf_vid before any API call; true from a browser means that contract"
    " broke"
)


class EventsAccepted(BaseModel):
    accepted: int
    visitor_id: str
    visitor_minted: bool = Field(description=_MINTED)


# ---------- Experiments ----------

ExperimentStatus = Literal["draft", "running", "stopped"]


class VariantIn(BaseModel):
    key: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    weight: int = Field(ge=1, le=10_000)


class VariantOut(BaseModel):
    key: str
    weight: int


class ExperimentCreate(BaseModel):
    key: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    description: str = Field(default="", max_length=2000)
    variants: list[VariantIn] = Field(min_length=2, max_length=10, description="The first variant is the control")


class ExperimentUpdate(BaseModel):
    """Description can change any time; variants only while the experiment is a draft."""

    description: str | None = Field(default=None, max_length=2000)
    variants: list[VariantIn] | None = Field(default=None, min_length=2, max_length=10)


class Experiment(BaseModel):
    id: int
    key: str
    description: str
    variants: list[VariantOut]
    control: str
    status: ExperimentStatus
    started_at: datetime | None
    stopped_at: datetime | None
    created_at: datetime


class ExperimentPreset(BaseModel):
    experiment: Experiment
    created: bool


class ExperimentSeed(BaseModel):
    experiment: Experiment
    created: bool = Field(description="This call created the experiment")
    started: bool = Field(description="This call moved it from draft to running")


class Assignment(BaseModel):
    experiment_key: str
    variant: str
    recorded: bool = Field(
        description="Whether this visitor is counted as exposed (recorded on their first request). False when the"
        " experiment isn't running (control is shown) and when this IP's budget of new exposures is spent (the"
        " variant is still the visitor's own)"
    )
    visitor_id: str
    visitor_minted: bool = Field(description=_MINTED)


class Comparison(BaseModel):
    """This variant against the control. Rates and differences are fractions (0.05 = 5 points)."""

    diff: float = Field(description="Conversion rate minus the control's (absolute)")
    relative_lift: float | None = Field(description="diff / control rate; null when the control rate is 0")
    z: float
    p_value: float
    ci_low: float = Field(description="95% confidence interval for diff, lower bound")
    ci_high: float
    significant: bool = Field(description="p < 0.05; only meaningful at the planned sample size")


class VariantResult(BaseModel):
    key: str
    weight: int
    is_control: bool
    visitors: int
    conversions: int
    conversion_rate: float
    revenue_cents: int
    revenue_per_visitor_cents: int
    currency: str
    comparison: Comparison | None = Field(
        description="Null for the control, and when the test is undefined (an empty group, or no variance)"
    )
    warnings: list[str]


class SampleRatio(BaseModel):
    """Sample ratio mismatch check: observed visitors per variant against the weights."""

    expected_visitors: list[float] = Field(description="Per variant, in the order of `variants`")
    chi_square: float
    degrees_of_freedom: int
    p_value: float
    mismatch: bool = Field(
        description="p < 0.001: the split doesn't match the weights, so the arms aren't comparable and no"
        " `significant` result should be trusted"
    )


class ExperimentResults(BaseModel):
    experiment: Experiment
    variants: list[VariantResult]
    sample_ratio: SampleRatio | None = Field(
        description="Null until every variant expects at least 5 visitors (too few to test the split)"
    )
    warnings: list[str] = Field(description="Experiment-level warnings, e.g. a sample ratio mismatch")
    method: str


# ---------- Metrics ----------


class DayMetrics(BaseModel):
    day: date
    orders: int
    gross_cents: int
    refunds_cents: int
    net_cents: int
    cumulative_net_cents: int = Field(description="Net revenue from the first day of the range through this one")
    active_subscriptions: int


class RevenueTotals(BaseModel):
    orders: int
    gross_cents: int
    refunds_cents: int
    net_cents: int


class ChurnOut(BaseModel):
    active_at_start: int
    churned: int
    rate: float | None = Field(description="churned / active_at_start; null when nothing was active")


class RefundsOut(BaseModel):
    count: int
    total_cents: int


class TopProduct(BaseModel):
    rank: int
    product_id: int
    name: str
    units: int
    orders: int
    revenue_cents: int


class FunnelStep(BaseModel):
    step: Literal["page_view", "add_to_cart", "checkout_started", "order_paid"]
    visitors: int
    rate_from_previous: float | None
    rate_from_start: float | None


class Metrics(BaseModel):
    from_: date = Field(alias="from", serialization_alias="from")
    to: date
    currency: str
    days: list[DayMetrics]
    totals: RevenueTotals
    mrr_cents: int = Field(description="Monthly recurring revenue now, at list price")
    active_subscriptions: int = Field(description="Paying (active or past_due) subscriptions now")
    churn: ChurnOut
    refunds: RefundsOut
    top_products: list[TopProduct]
    funnel: list[FunnelStep]

    model_config = {"populate_by_name": True}
