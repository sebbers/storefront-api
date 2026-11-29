"""The HTTP rate-service client, against httpx.MockTransport (never the network)."""

from collections.abc import Callable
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
