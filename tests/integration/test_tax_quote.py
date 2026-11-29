"""quote_tax: the contract checkout and renewals call."""

import inspect
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.domain.lines import PricedLine
from app.services import tax, tax_lookup
from app.services.tax_lookup import ServiceAnswer, hash_for
from tests.factories.tax import FRESNO, OREGON, SF, StubService, cache_into, make_rate

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_configured_service(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_into(db, monkeypatch)
    monkeypatch.setattr(tax_lookup, "default_service", lambda: None)


def line(unit: int, qty: int = 1, price_id: int = 1) -> PricedLine:
    return PricedLine(
        price_id=price_id,
        product_id=price_id,
        product_name="X",
        price_kind="one_time",
        unit_amount_cents=unit,
        quantity=qty,
    )


def test_signature_is_the_contract() -> None:
    params = inspect.signature(tax.quote_tax).parameters
    assert list(params) == ["session", "lines", "line_discounts", "address", "now"]
    assert all(params[p].kind is inspect.Parameter.KEYWORD_ONLY for p in ("lines", "line_discounts", "address", "now"))


def test_no_address_means_no_tax(db: Session) -> None:
    make_rate(db, rate_bps=725)
    result = tax.quote_tax(db, lines=[line(1000)], line_discounts=[0], address=None, now=NOW)
    assert (result.line_tax, result.line_rate_bps, result.jurisdiction, result.detail) == ([0], [None], None, {})


def test_unregistered_address_means_no_tax(db: Session) -> None:
    make_rate(db, rate_bps=725)
    result = tax.quote_tax(db, lines=[line(1000), line(500)], line_discounts=[0, 0], address=OREGON, now=NOW)
    assert result.total_cents == 0 and result.line_rate_bps == [None, None] and result.jurisdiction is None


def test_tax_per_line_with_discounts_and_detail(db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725)
    lines = [line(10000, price_id=1), line(999, 3, price_id=2), line(10, price_id=3)]
    result = tax.quote_tax(db, lines=lines, line_discounts=[1000, 0, 0], address=FRESNO, now=NOW)
    # 9000 x 7.25% = 652.5 -> 653; 2997 x 7.25% = 217.28 -> 217; 10 x 7.25% = 0.725 -> 1
    assert result.line_tax == [653, 217, 1]
    assert result.total_cents == 871
    assert result.line_rate_bps == [725, 725, 725]
    assert result.jurisdiction == "California"
    assert result.detail == {
        "source": "table",
        "rate_bps": 725,
        "jurisdiction": "California",
        "address_hash": hash_for(FRESNO).hex(),
        "tz": "America/Los_Angeles",
    }


def test_quote_uses_the_service_when_configured(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725)
    svc = StubService(answer=ServiceAnswer("SF Special", 888))
    monkeypatch.setattr(tax_lookup, "default_service", lambda: svc)
    result = tax.quote_tax(db, lines=[line(10000)], line_discounts=[0], address=SF, now=NOW)
    assert result.line_tax == [888]
    assert result.detail["source"] == "service" and result.jurisdiction == "SF Special"


def test_quote_uses_the_rate_for_nows_date(db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725, end=date(2026, 6, 15))
    make_rate(db, jurisdiction="California", rate_bps=750, start=date(2026, 6, 15))
    day_before = tax.quote_tax(db, lines=[line(10000)], line_discounts=[0], address=FRESNO, now=NOW - timedelta(days=1))
    on_the_day = tax.quote_tax(db, lines=[line(10000)], line_discounts=[0], address=FRESNO, now=NOW)
    assert day_before.line_tax == [725] and on_the_day.line_tax == [750]


def test_tax_date_is_the_local_date_in_the_zone() -> None:
    # 23:30 on the 14th in Los Angeles is already the 15th in UTC, but still the 14th there.
    pacific = timezone(timedelta(hours=-7))
    late = datetime(2026, 6, 14, 23, 30, tzinfo=pacific)
    assert tax.tax_date(late, "America/Los_Angeles") == date(2026, 6, 14)
    assert tax.tax_date(late) == date(2026, 6, 15)  # UTC by default
    assert tax.tax_date(datetime(2026, 6, 14, 23, 30)) == date(2026, 6, 14)  # naive = UTC
    assert tax.tax_date(datetime(2026, 7, 1, 1, tzinfo=UTC), "America/New_York") == date(2026, 6, 30)


def test_ca_rate_change_applies_at_pacific_midnight_not_utc(db: Session) -> None:
    # New rate from 2026-07-01. 18:00 PDT on June 30 is 01:00 UTC on July 1: still the old rate.
    make_rate(db, jurisdiction="California", rate_bps=725, end=date(2026, 7, 1))
    make_rate(db, jurisdiction="California", rate_bps=750, start=date(2026, 7, 1))
    june_30_evening = datetime(2026, 7, 1, 1, tzinfo=UTC)
    july_1_morning = datetime(2026, 7, 1, 7, 30, tzinfo=UTC)  # 00:30 PDT on July 1
    before = tax.quote_tax(db, lines=[line(10000)], line_discounts=[0], address=FRESNO, now=june_30_evening)
    after = tax.quote_tax(db, lines=[line(10000)], line_discounts=[0], address=FRESNO, now=july_1_morning)
    assert before.line_tax == [725] and before.detail["tz"] == "America/Los_Angeles"
    assert after.line_tax == [750]


def test_unknown_region_uses_utc(db: Session) -> None:
    make_rate(db, jurisdiction="Somewhere", country="ZZ", region="Q1", rate_bps=500)
    addr = FRESNO.model_copy(update={"country": "ZZ", "region": "Q1"})
    result = tax.quote_tax(db, lines=[line(10000)], line_discounts=[0], address=addr, now=NOW)
    assert result.line_tax == [500] and result.detail["tz"] == "UTC"


def test_full_state_name_is_taxed_like_the_code(db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725)
    addr = FRESNO.model_copy(update={"region": "California"})
    result = tax.quote_tax(db, lines=[line(10000)], line_discounts=[0], address=addr, now=NOW)
    assert result.line_tax == [725] and result.jurisdiction == "California"


def test_empty_cart_quotes_empty(db: Session) -> None:
    make_rate(db, rate_bps=725)
    result = tax.quote_tax(db, lines=[], line_discounts=[], address=FRESNO, now=NOW)
    assert result.line_tax == [] and result.total_cents == 0
