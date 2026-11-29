"""The HTTP rate-service client, against httpx.MockTransport (never the network)."""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from app.config import get_settings
from app.schemas.common import Address
from app.services import tax_lookup
from app.services.tax_lookup import HttpTaxService, ServiceAnswer, TaxServiceError, parse_service_answer

URL = "https://tax.example.test/v1/rates"
ADDR = Address(line1="1 Market St", city="San Francisco", region="CA", postal_code="94102", country="US")


def service(handler: Callable[[httpx.Request], httpx.Response]) -> HttpTaxService:
    return HttpTaxService(URL, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_sends_the_address_as_query_params_and_parses_the_answer() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"jurisdiction": "San Francisco", "rate_bps": 863})

    assert service(handler).lookup(ADDR) == ServiceAnswer("San Francisco", 863)
    params = dict(seen[0].url.params)
    assert params == {
        "line1": "1 Market St",
        "city": "San Francisco",
        "region": "CA",
        "postal_code": "94102",
        "country": "US",
    }
    assert seen[0].method == "GET"
    assert str(seen[0].url).startswith(URL)


def test_uses_a_three_second_timeout() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={"jurisdiction": "X", "rate_bps": 1})

    service(handler).lookup(ADDR)
    assert seen[0] == {"connect": 3.0, "read": 3.0, "write": 3.0, "pool": 3.0}


@pytest.mark.parametrize(
    "respond",
    [
        lambda r: httpx.Response(500, json={"error": "down"}),
        lambda r: httpx.Response(404),
        lambda r: httpx.Response(200, text="not json"),
        lambda r: httpx.Response(200, json=["a", "list"]),
        lambda r: httpx.Response(200, json={"jurisdiction": "X"}),
        lambda r: httpx.Response(200, json={"jurisdiction": "", "rate_bps": 100}),
        lambda r: httpx.Response(200, json={"jurisdiction": "X", "rate_bps": 7.25}),
        lambda r: httpx.Response(200, json={"jurisdiction": "X", "rate_bps": "725"}),
        lambda r: httpx.Response(200, json={"jurisdiction": "X", "rate_bps": 3001}),
        lambda r: httpx.Response(200, json={"jurisdiction": "X", "rate_bps": -1}),
        lambda r: httpx.Response(200, json={"jurisdiction": "X", "rate_bps": True}),
    ],
)
def test_any_bad_response_raises_tax_service_error(respond: Callable[[httpx.Request], httpx.Response]) -> None:
    with pytest.raises(TaxServiceError):
        service(respond).lookup(ADDR)


@pytest.mark.parametrize(
    "exc", [httpx.ConnectTimeout("slow"), httpx.ReadTimeout("slow"), httpx.ConnectError("refused")]
)
def test_transport_failures_raise_tax_service_error(exc: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    with pytest.raises(TaxServiceError):
        service(handler).lookup(ADDR)


def test_parse_strips_the_jurisdiction() -> None:
    assert parse_service_answer({"jurisdiction": "  LA  ", "rate_bps": 0}) == ServiceAnswer("LA", 0)


def test_default_service_follows_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "tax_service_url", "")
    assert tax_lookup.default_service() is None
    monkeypatch.setattr(get_settings(), "tax_service_url", URL)
    svc = tax_lookup.default_service()
    assert isinstance(svc, HttpTaxService) and svc.url == URL and svc.timeout == 3.0


# ---------------------------------------------------------------- no address in errors


@pytest.mark.parametrize("status", [503, 500, 404, 302])
def test_status_errors_do_not_carry_the_url_or_address(status: int) -> None:
    secret_url = URL + "?api_key=sekrit"
    svc = HttpTaxService(
        secret_url, client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    )
    with pytest.raises(TaxServiceError) as info:
        svc.lookup(ADDR)
    message = str(info.value)
    assert info.value.status == status and str(status) in message
    for leak in ("Market", "94102", "San Francisco", "sekrit", "tax.example.test"):
        assert leak not in message
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_transport_errors_do_not_carry_the_url_or_address() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not connect to {request.url}")

    with pytest.raises(TaxServiceError) as info:
        service(handler).lookup(ADDR)
    assert str(info.value) == "ConnectError"
    assert info.value.__cause__ is None and info.value.__suppress_context__


# ---------------------------------------------------------------- one total deadline


class Trickle(httpx.SyncByteStream):
    """A body that arrives one byte at a time: each read is quick, so httpx's per-read timeout
    never fires, but the whole body takes `count * delay` seconds."""

    def __init__(self, count: int, delay: float):
        self.count = count
        self.delay = delay
        self.sent = 0

    def __iter__(self) -> Iterator[bytes]:
        for _ in range(self.count):
            time.sleep(self.delay)
            self.sent += 1
            yield b" "


def test_a_trickling_body_is_cut_off_at_the_total_deadline() -> None:
    stream = Trickle(count=40, delay=0.05)  # 2s in all; each chunk well under the read timeout
    svc = HttpTaxService(
        URL,
        client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=stream))),
        timeout=0.3,
    )
    started = time.monotonic()
    with pytest.raises(TaxServiceError, match="deadline"):
        svc.lookup(ADDR)
    assert time.monotonic() - started < 1.0
    assert stream.sent < 40


def test_an_oversized_body_is_rejected() -> None:
    big = b'{"jurisdiction": "' + b"x" * 10_000 + b'", "rate_bps": 1}'
    with pytest.raises(TaxServiceError, match="too large"):
        service(lambda r: httpx.Response(200, content=big)).lookup(ADDR)


def test_call_service_stops_waiting_at_the_deadline() -> None:
    release = threading.Event()

    class Hung:
        def lookup(self, address: Address) -> ServiceAnswer:
            release.wait(5)  # a blocking read no per-phase timeout ends
            return ServiceAnswer("late", 1)

    started = time.monotonic()
    try:
        with pytest.raises(TaxServiceError, match="deadline"):
            tax_lookup.call_service(Hung(), ADDR, deadline=0.2)
        assert time.monotonic() - started < 1.0
    finally:
        release.set()


def test_the_default_deadline_is_three_seconds_in_total() -> None:
    assert tax_lookup.SERVICE_DEADLINE_SECONDS == 3.0


def test_call_service_is_busy_when_every_slot_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(tax_lookup, "_SLOTS", slots)
    calls: list[Address] = []

    class Counting:
        def lookup(self, address: Address) -> ServiceAnswer:
            calls.append(address)
            return ServiceAnswer("X", 1)

    with pytest.raises(tax_lookup.TaxServiceBusy):
        tax_lookup.call_service(Counting(), ADDR)
    assert calls == []
    slots.release()
    assert tax_lookup.call_service(Counting(), ADDR) == ServiceAnswer("X", 1)
    # The slot is given back once the call ends.
    assert slots.acquire(blocking=False)
