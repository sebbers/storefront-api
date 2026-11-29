"""Address -> (jurisdiction, rate_bps, source) for a date.

Precedence:

1. **Cache** (`tax_lookups`), keyed by sha256 of the normalized address
   (`app.domain.tax.address_hash`), reused while `fetched_at` is under 30 days old.
2. **Rate service**, when `settings.tax_service_url` is set:
   `GET {url}?line1=&city=&region=&postal_code=&country=` -> `{"jurisdiction": str, "rate_bps": int}`
   with a 3 second timeout. A good answer is cached with source "service". Any failure
   (network, timeout, non-2xx, malformed body, out-of-range rate) is logged and we fall back.
3. **Postal fallback**: a `tax_rates` row for (country, postal_code) whose effective range
   contains the date. Source "postal_fallback".
4. **Region table**: a `tax_rates` row for (country, region) with no postal code, effective on
   the date. Source "table".

No match means no tax: we only collect where we have registered (and loaded a rate).

Only service answers are cached. Table and postal results are cheap local reads that must
follow the date-effective rates exactly (a rate change on the 15th applies on the 15th), and
caching a fallback taken during a service outage would pin it for 30 days after the service
recovered.

The HTTP client is injectable: pass `service=` explicitly (tests use an `httpx.MockTransport`
or a stub), or override `default_service` for code paths that can't pass it, such as
`quote_tax`. Tests never reach the network.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
import structlog
from sqlalchemy.orm import Session

from app.config import get_settings
from app.domain.tax import MAX_RATE_BPS, address_hash, normalize_country, normalize_postal_code, normalize_region
from app.repositories import tax as repo
from app.schemas.common import Address

log = structlog.get_logger()

CACHE_TTL = timedelta(days=30)
SERVICE_TIMEOUT_SECONDS = 3.0

Source = Literal["service", "postal_fallback", "table"]


@dataclass(frozen=True)
class TaxLocation:
    jurisdiction: str
    rate_bps: int
    source: Source
    address_hash: bytes
    cached: bool = False


@dataclass(frozen=True)
class ServiceAnswer:
    jurisdiction: str
    rate_bps: int


class TaxServiceError(Exception):
    pass


class TaxService(Protocol):
    def lookup(self, address: Address) -> ServiceAnswer:
        """The jurisdiction and rate for an address. Raises on any failure."""
        ...


def parse_service_answer(body: Any) -> ServiceAnswer:
    """Validate the generic contract `{"jurisdiction": str, "rate_bps": int}`."""
    if not isinstance(body, dict):
        raise TaxServiceError("response is not a JSON object")
    jurisdiction = body.get("jurisdiction")
    rate = body.get("rate_bps")
    if not isinstance(jurisdiction, str) or not jurisdiction.strip() or len(jurisdiction) > 200:
        raise TaxServiceError("missing or invalid jurisdiction")
    if not isinstance(rate, int) or isinstance(rate, bool) or not 0 <= rate <= MAX_RATE_BPS:
        raise TaxServiceError("missing or invalid rate_bps")
    return ServiceAnswer(jurisdiction=jurisdiction.strip(), rate_bps=rate)


class HttpTaxService:
    """The generic rate service over HTTP. Pass `client` to inject a transport (tests)."""

    def __init__(self, url: str, *, client: httpx.Client | None = None, timeout: float = SERVICE_TIMEOUT_SECONDS):
        self.url = url
        self.timeout = timeout
        self._client = client

    def lookup(self, address: Address) -> ServiceAnswer:
        params = {
            "line1": address.line1,
            "city": address.city,
            "region": address.region,
            "postal_code": address.postal_code,
            "country": address.country,
        }
        try:
            if self._client is not None:
                response = self._client.get(self.url, params=params, timeout=self.timeout)
            else:
                response = httpx.get(self.url, params=params, timeout=self.timeout)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TaxServiceError(f"{type(exc).__name__}: {exc}") from exc
        return parse_service_answer(body)


def default_service() -> TaxService | None:
    """The configured rate service, or None when TAX_SERVICE_URL is empty."""
    url = get_settings().tax_service_url
    return HttpTaxService(url) if url else None


class _Default:
    pass


DEFAULT = _Default()


def hash_for(address: Address) -> bytes:
    return address_hash(address.line1, address.city, address.region, address.postal_code, address.country)


def lookup(
    session: Session,
    address: Address,
    *,
    on: date,
    now: datetime,
    service: TaxService | _Default | None = DEFAULT,
) -> TaxLocation | None:
    """Resolve an address to the rate in force on `on`. `now` dates cache entries."""
    h = hash_for(address)

    cached = repo.get_lookup_by_hash(session, h)
    if cached is not None and cached.fetched_at > now - CACHE_TTL:
        return TaxLocation(cached.jurisdiction, cached.rate_bps, as_source(cached.source), h, cached=True)

    svc = default_service() if isinstance(service, _Default) else service
    if svc is not None:
        try:
            answer = svc.lookup(address)
        except Exception as exc:  # any failure falls back to our own tables
            log.warning("tax_service_failed", error=str(exc), error_type=type(exc).__name__)
        else:
            repo.upsert_lookup(
                session,
                address_hash=h,
                jurisdiction=answer.jurisdiction,
                rate_bps=answer.rate_bps,
                source="service",
                fetched_at=now,
            )
            return TaxLocation(answer.jurisdiction, answer.rate_bps, "service", h)

    country = normalize_country(address.country)
    postal = normalize_postal_code(address.country, address.postal_code)
    if postal:
        row = repo.find_postal_rate(session, country=country, postal_code=postal, on=on)
        if row is not None:
            return TaxLocation(row.jurisdiction, row.rate_bps, "postal_fallback", h)

    region = normalize_region(address.region)
    if region:
        row = repo.find_region_rate(session, country=country, region=region, on=on)
        if row is not None:
            return TaxLocation(row.jurisdiction, row.rate_bps, "table", h)
    return None


def as_source(value: str) -> Source:
    if value == "postal_fallback":
        return "postal_fallback"
    if value == "table":
        return "table"
    return "service"
