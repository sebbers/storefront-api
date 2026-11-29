"""Address -> rate lookup: precedence, cache reuse and expiry, service fallback, effective dates."""

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.schemas.common import Address
from app.services import tax_lookup
from app.services.tax_lookup import HttpTaxService, ServiceAnswer, TaxServiceError, hash_for, lookup
from tests.factories.tax import FRESNO, OREGON, SF, StubService, lookup_count, make_lookup, make_rate

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)
TODAY = NOW.date()


@pytest.fixture(autouse=True)
def _no_configured_service(monkeypatch: pytest.MonkeyPatch) -> None:
    # Calls that don't pass service= use default_service(); make sure that's never the network.
    monkeypatch.setattr(tax_lookup, "default_service", lambda: None)


@pytest.fixture
def ca_rates(db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725)
    make_rate(db, jurisdiction="San Francisco", rate_bps=862, postal_code="94102")


# ---------------------------------------------------------------- precedence


def test_region_table_when_nothing_else_matches(db: Session, ca_rates: None) -> None:
    loc = lookup(db, FRESNO, on=TODAY, now=NOW, service=None)
    assert loc is not None
    assert (loc.jurisdiction, loc.rate_bps, loc.source) == ("California", 725, "table")
    assert loc.address_hash == hash_for(FRESNO)


def test_postal_fallback_beats_the_region_table(db: Session, ca_rates: None) -> None:
    loc = lookup(db, SF, on=TODAY, now=NOW, service=None)
    assert loc is not None
    assert (loc.jurisdiction, loc.rate_bps, loc.source) == ("San Francisco", 862, "postal_fallback")


def test_zip_plus_four_and_messy_input_still_match(db: Session, ca_rates: None) -> None:
    messy = Address(line1="1 market st.", city="san francisco", region=" ca ", postal_code="94102-4000", country="us")
    loc = lookup(db, messy, on=TODAY, now=NOW, service=None)
    assert loc is not None and loc.source == "postal_fallback"


def test_service_beats_the_tables(db: Session, ca_rates: None) -> None:
    svc = StubService(answer=ServiceAnswer("SF Special District", 888))
    loc = lookup(db, SF, on=TODAY, now=NOW, service=svc)
    assert loc is not None
    assert (loc.jurisdiction, loc.rate_bps, loc.source, loc.cached) == ("SF Special District", 888, "service", False)
    assert len(svc.calls) == 1


def test_fresh_cache_beats_the_service(db: Session, ca_rates: None) -> None:
    make_lookup(db, SF, jurisdiction="Cached SF", rate_bps=870, fetched_at=NOW - timedelta(days=29))
    svc = StubService(answer=ServiceAnswer("Live SF", 888))
    loc = lookup(db, SF, on=TODAY, now=NOW, service=svc)
    assert loc is not None
    assert (loc.jurisdiction, loc.rate_bps, loc.source, loc.cached) == ("Cached SF", 870, "service", True)
    assert svc.calls == []


def test_no_matching_rate_means_no_tax(db: Session, ca_rates: None) -> None:
    # We only collect where we're registered: no Oregon rows, no tax.
    assert lookup(db, OREGON, on=TODAY, now=NOW, service=None) is None


def test_other_country_with_the_same_region_code_does_not_match(db: Session, ca_rates: None) -> None:
    canada = Address(line1="1 Rue", city="Quebec", region="CA", postal_code="94102", country="CA")
    assert lookup(db, canada, on=TODAY, now=NOW, service=None) is None


def test_postal_rows_are_not_used_as_region_rates(db: Session) -> None:
    make_rate(db, jurisdiction="San Francisco", rate_bps=862, postal_code="94102")
    assert lookup(db, FRESNO, on=TODAY, now=NOW, service=None) is None


def test_lookup_uses_the_default_service_when_none_is_passed(
    db: Session, ca_rates: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = StubService(answer=ServiceAnswer("Default Service", 900))
    monkeypatch.setattr(tax_lookup, "default_service", lambda: svc)
    loc = lookup(db, FRESNO, on=TODAY, now=NOW)
    assert loc is not None and loc.source == "service" and len(svc.calls) == 1


# ---------------------------------------------------------------- cache


def test_service_answer_is_cached_and_reused(db: Session, ca_rates: None) -> None:
    svc = StubService(answer=ServiceAnswer("SF Special District", 888))
    lookup(db, SF, on=TODAY, now=NOW, service=svc)
    row = db.execute(text("SELECT * FROM tax_lookups WHERE address_hash = :h"), {"h": hash_for(SF)}).one()
    assert (row.jurisdiction, row.rate_bps, row.source, row.fetched_at) == ("SF Special District", 888, "service", NOW)

    # Same address written differently, 29 days later: served from the cache, no second call.
    same = Address(line1="1 MARKET ST", city="San Francisco", region="CA", postal_code="94102-1111", country="US")
    later = NOW + timedelta(days=29)
    loc = lookup(db, same, on=later.date(), now=later, service=svc)
    assert loc is not None and loc.cached and loc.rate_bps == 888
    assert len(svc.calls) == 1
    assert lookup_count(db) == 1


def test_cache_expires_after_30_days(db: Session, ca_rates: None) -> None:
    make_lookup(db, SF, jurisdiction="Old", rate_bps=850, fetched_at=NOW - timedelta(days=30))
    svc = StubService(answer=ServiceAnswer("New", 875))
    loc = lookup(db, SF, on=TODAY, now=NOW, service=svc)
    assert loc is not None and (loc.jurisdiction, loc.rate_bps, loc.cached) == ("New", 875, False)
    assert len(svc.calls) == 1
    row = db.execute(text("SELECT * FROM tax_lookups WHERE address_hash = :h"), {"h": hash_for(SF)}).one()
    assert (row.jurisdiction, row.rate_bps, row.fetched_at) == ("New", 875, NOW)  # refreshed in place
    assert lookup_count(db) == 1


def test_expired_cache_without_a_service_falls_back_to_the_tables(db: Session, ca_rates: None) -> None:
    make_lookup(db, SF, jurisdiction="Old", rate_bps=850, fetched_at=NOW - timedelta(days=31))
    loc = lookup(db, SF, on=TODAY, now=NOW, service=None)
    assert loc is not None and loc.source == "postal_fallback" and loc.rate_bps == 862


def test_table_results_are_not_cached(db: Session, ca_rates: None) -> None:
    lookup(db, SF, on=TODAY, now=NOW, service=None)
    lookup(db, FRESNO, on=TODAY, now=NOW, service=None)
    assert lookup_count(db) == 0


# ---------------------------------------------------------------- service failure


@pytest.mark.parametrize(
    "error",
    [TaxServiceError("timeout"), httpx.ConnectError("refused"), RuntimeError("bug in the client")],
)
def test_service_failure_falls_back_to_postal_then_table(db: Session, ca_rates: None, error: Exception) -> None:
    svc = StubService(error=error)
    sf = lookup(db, SF, on=TODAY, now=NOW, service=svc)
    fresno = lookup(db, FRESNO, on=TODAY, now=NOW, service=svc)
    assert sf is not None and (sf.source, sf.rate_bps) == ("postal_fallback", 862)
    assert fresno is not None and (fresno.source, fresno.rate_bps) == ("table", 725)
    assert len(svc.calls) == 2
    assert lookup_count(db) == 0  # a fallback taken during an outage is never cached


def test_http_service_timeout_falls_back(db: Session, ca_rates: None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("took more than 3s")

    svc = HttpTaxService("https://tax.example.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    loc = lookup(db, SF, on=TODAY, now=NOW, service=svc)
    assert loc is not None and loc.source == "postal_fallback"


def test_http_service_answer_end_to_end(db: Session) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["postal_code"] == "94102"
        return httpx.Response(200, json={"jurisdiction": "SF via service", "rate_bps": 863})

    svc = HttpTaxService("https://tax.example.test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    loc = lookup(db, SF, on=TODAY, now=NOW, service=svc)
    assert loc is not None and (loc.jurisdiction, loc.rate_bps, loc.source) == ("SF via service", 863, "service")
    assert lookup_count(db) == 1


# ---------------------------------------------------------------- effective dates


def test_rate_change_mid_month(db: Session) -> None:
    # 7.25% until 2026-06-15 (exclusive), 7.50% from the 15th: adjacent ranges.
    make_rate(db, jurisdiction="California", rate_bps=725, start=date(2020, 1, 1), end=date(2026, 6, 15))
    make_rate(db, jurisdiction="California", rate_bps=750, start=date(2026, 6, 15))
    rates = {
        day: lookup(db, FRESNO, on=day, now=NOW, service=None)
        for day in (date(2026, 6, 1), date(2026, 6, 14), date(2026, 6, 15), date(2026, 6, 30))
    }
    assert {d: (loc.rate_bps if loc else None) for d, loc in rates.items()} == {
        date(2026, 6, 1): 725,
        date(2026, 6, 14): 725,
        date(2026, 6, 15): 750,
        date(2026, 6, 30): 750,
    }


def test_postal_rate_change_mid_month(db: Session) -> None:
    make_rate(db, jurisdiction="San Francisco", rate_bps=862, postal_code="94102", end=date(2026, 6, 10))
    make_rate(db, jurisdiction="San Francisco", rate_bps=900, postal_code="94102", start=date(2026, 6, 10))
    before = lookup(db, SF, on=date(2026, 6, 9), now=NOW, service=None)
    after = lookup(db, SF, on=date(2026, 6, 10), now=NOW, service=None)
    assert before is not None and before.rate_bps == 862
    assert after is not None and after.rate_bps == 900


def test_rate_not_yet_in_effect_or_expired_does_not_apply(db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725, start=date(2027, 1, 1))
    make_rate(db, jurisdiction="Old California", rate_bps=700, start=date(2019, 1, 1), end=date(2020, 1, 1))
    assert lookup(db, FRESNO, on=TODAY, now=NOW, service=None) is None


def test_expired_postal_rate_falls_through_to_the_region(db: Session) -> None:
    make_rate(db, jurisdiction="California", rate_bps=725)
    make_rate(db, jurisdiction="San Francisco", rate_bps=862, postal_code="94102", end=date(2026, 1, 1))
    loc = lookup(db, SF, on=TODAY, now=NOW, service=None)
    assert loc is not None and (loc.source, loc.rate_bps) == ("table", 725)
