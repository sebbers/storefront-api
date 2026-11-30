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

The cache entry is written in its own short transaction (`store_lookup`), not the caller's: the
checkout quote never commits, so an answer written in its session was rolled back and every
quote paid for another outbound call. It also keeps the upsert's row lock out of checkout's
long transaction. A failed cache write is logged and ignored.

Bounding the outbound call (it can run inside checkout's transaction):

- **One total deadline** (`SERVICE_DEADLINE_SECONDS`, 3s). httpx timeouts are per phase and
  the read timer restarts on every chunk, so the call runs in a worker thread and we wait for
  it at most 3s in all; the client also streams the body, stops at the deadline and caps the
  body at `MAX_BODY_BYTES`, so a trickling server can't hold the worker either.
- **A concurrency cap** (`MAX_CONCURRENT_CALLS` per process). When every slot is busy
  (a slow service, or a script quoting random addresses) we skip the service and use the
  tables instead of queueing up DB connections behind it.
- **Field length limits**: an address with a field over `MAX_FIELD_LENGTH` characters is never
  forwarded to the service.

Logs never carry the address: failures log the exception type and HTTP status only (an
httpx error's text includes the full request URL, i.e. the street address and any API key).

The HTTP client is injectable: pass `service=` explicitly (tests use an `httpx.MockTransport`
or a stub), or override `default_service` for code paths that can't pass it, such as
`quote_tax`. Tests never reach the network.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
import structlog
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import transaction
from app.domain.tax import MAX_RATE_BPS, address_hash, normalize_country, normalize_postal_code, normalize_region
from app.repositories import tax as repo
from app.schemas.common import Address

log = structlog.get_logger()

CACHE_TTL = timedelta(days=30)
SERVICE_TIMEOUT_SECONDS = 3.0
SERVICE_DEADLINE_SECONDS = SERVICE_TIMEOUT_SECONDS  # total wall-clock wait for one service call
MAX_BODY_BYTES = 4096
MAX_FIELD_LENGTH = 200
MAX_CONCURRENT_CALLS = 4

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
    """A failed service call. The message never contains the request URL or the address."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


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
    """The generic rate service over HTTP. Pass `client` to inject a transport (tests).

    `timeout` is both httpx's per-phase timeout and a total deadline on reading the response:
    the body is streamed, and reading stops once `timeout` seconds have passed since the call
    began or the body exceeds MAX_BODY_BYTES. (`lookup` adds a hard wall-clock bound on top.)
    """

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
        deadline = time.monotonic() + self.timeout
        try:
            if self._client is not None:
                raw = self._fetch(self._client, params, deadline)
            else:
                with httpx.Client() as client:
                    raw = self._fetch(client, params, deadline)
        except httpx.HTTPError as exc:
            # str(exc) of an httpx error includes the request URL: the address. Type only.
            raise TaxServiceError(type(exc).__name__) from None
        try:
            body = json.loads(raw)
        except ValueError:
            raise TaxServiceError("response is not valid JSON") from None
        return parse_service_answer(body)

    def _fetch(self, client: httpx.Client, params: dict[str, str], deadline: float) -> bytes:
        with client.stream("GET", self.url, params=params, timeout=self.timeout) as response:
            if not 200 <= response.status_code < 300:
                raise TaxServiceError(f"HTTP {response.status_code}", status=response.status_code)
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BODY_BYTES:
                    raise TaxServiceError("response too large", status=response.status_code)
                if time.monotonic() > deadline:
                    raise TaxServiceError("deadline exceeded", status=response.status_code)
            if time.monotonic() > deadline:
                raise TaxServiceError("deadline exceeded", status=response.status_code)
            return bytes(body)


# Service calls run here so the caller can stop waiting at the deadline even when a call is
# stuck inside a blocking read. A call that overruns keeps its slot until it really ends.
_EXECUTOR = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_CALLS, thread_name_prefix="tax-service")
_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_CALLS)


class TaxServiceBusy(TaxServiceError):
    """Every service slot is taken: skip the service rather than queue behind it."""


def call_service(svc: "TaxService", address: Address, *, deadline: float | None = None) -> ServiceAnswer:
    """`svc.lookup(address)` with a hard wall-clock bound (default SERVICE_DEADLINE_SECONDS)."""
    # Bind the semaphore once: a call that outlives its caller must release the same semaphore
    # it acquired, even if the module-level one has been replaced (tests, reconfiguration).
    slots = _SLOTS
    if not slots.acquire(blocking=False):
        raise TaxServiceBusy("all service slots are busy")

    def run() -> ServiceAnswer:
        try:
            return svc.lookup(address)
        finally:
            slots.release()

    try:
        future = _EXECUTOR.submit(run)
    except BaseException:
        slots.release()
        raise
    try:
        return future.result(timeout=SERVICE_DEADLINE_SECONDS if deadline is None else deadline)
    except TimeoutError:
        raise TaxServiceError("deadline exceeded") from None


def _forwardable(address: Address) -> bool:
    fields = (address.line1, address.city, address.region, address.postal_code, address.country)
    return all(len(f) <= MAX_FIELD_LENGTH for f in fields)


def _store_in_own_transaction(
    *, address_hash: bytes, jurisdiction: str, rate_bps: int, source: str, fetched_at: datetime
) -> None:
    with transaction() as s:
        repo.upsert_lookup(
            s,
            address_hash=address_hash,
            jurisdiction=jurisdiction,
            rate_bps=rate_bps,
            source=source,
            fetched_at=fetched_at,
        )


# Writes a cache entry and commits it independently of the caller's transaction. A module
# attribute so tests can point it at their rolled-back session.
store_lookup = _store_in_own_transaction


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
    if svc is not None and not _forwardable(address):
        log.warning("tax_service_skipped", reason="address_field_too_long")
    elif svc is not None:
        try:
            answer = call_service(svc, address)
        except Exception as exc:  # any failure falls back to our own tables
            # Never str(exc): an httpx error's text carries the request URL (the address).
            log.warning("tax_service_failed", error_type=type(exc).__name__, status=getattr(exc, "status", None))
        else:
            try:
                store_lookup(
                    address_hash=h,
                    jurisdiction=answer.jurisdiction,
                    rate_bps=answer.rate_bps,
                    source="service",
                    fetched_at=now,
                )
            except Exception as exc:  # the answer is still good; the next quote asks again
                log.warning("tax_lookup_cache_write_failed", error_type=type(exc).__name__)
            return TaxLocation(answer.jurisdiction, answer.rate_bps, "service", h)

    country = normalize_country(address.country)
    postal = normalize_postal_code(address.country, address.postal_code)
    if postal:
        row = repo.find_postal_rate(session, country=country, postal_code=postal, on=on)
        if row is not None:
            return TaxLocation(row.jurisdiction, row.rate_bps, "postal_fallback", h)

    region = normalize_region(address.region, address.country)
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
