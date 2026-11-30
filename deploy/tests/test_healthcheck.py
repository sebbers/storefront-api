"""scripts/healthcheck.py against a local fake of the API and the web app."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts import healthcheck

Route = tuple[int, str, bytes]

GOOD: dict[str, Route] = {
    "/readyz": (200, "application/json", b'{"status": "ready"}'),
    "/healthz": (200, "application/json", b'{"status": "ok"}'),
    "/": (200, "text/html; charset=utf-8", b"<html>Tillset</html>"),
    "/api/v1/catalog/categories": (200, "application/json", b"[]"),
    "/metrics": (404, "application/json", b'{"detail": "Not Found"}'),
    "/products": (200, "text/html", b'<html><div data-testid="product-card">Widget</div></html>'),
}


@pytest.fixture
def site() -> Iterator[tuple[str, dict[str, Route]]]:
    routes = dict(GOOD)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status, ctype, body = routes.get(self.path, (404, "text/plain", b"nope"))
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", routes
    finally:
        server.shutdown()
        server.server_close()


def run(base: str, *extra: str) -> int:
    return healthcheck.main(["--api", base, "--web", base, "--timeout", "0", "--interval", "0", *extra])


def test_all_pass(site: tuple[str, dict[str, Route]], capsys: pytest.CaptureFixture[str]) -> None:
    base, _ = site
    assert run(base) == 0
    out = capsys.readouterr().out
    assert "all checks passed" in out
    assert out.count("ok    ") == 5


@pytest.mark.parametrize(
    ("path", "route", "reason"),
    [
        ("/readyz", (503, "application/json", b'{"status": "migrations_pending"}'), "status 503"),
        ("/readyz", (200, "application/json", b'{"status": "starting"}'), "'starting'"),
        ("/", (200, "application/json", b"{}"), "content-type"),
        ("/api/v1/catalog/categories", (502, "text/html", b"Bad Gateway"), "status 502"),
        ("/api/v1/catalog/categories", (200, "text/html", b"<html>"), "not JSON"),
        ("/metrics", (200, "text/plain", b"# HELP"), "must not be public"),
    ],
)
def test_each_failure_fails_the_run(
    site: tuple[str, dict[str, Route]],
    capsys: pytest.CaptureFixture[str],
    path: str,
    route: Route,
    reason: str,
) -> None:
    base, routes = site
    routes[path] = route
    assert run(base) == 1
    captured = capsys.readouterr()
    assert reason in captured.out
    assert "FAILED" in captured.err


def test_unreachable_host_fails() -> None:
    assert healthcheck.main(["--api", "http://127.0.0.1:9", "--web", "", "--timeout", "0", "--no-metrics-check"]) == 1


def test_empty_web_skips_web_checks(site: tuple[str, dict[str, Route]], capsys: pytest.CaptureFixture[str]) -> None:
    base, routes = site
    del routes["/"]
    assert healthcheck.main(["--api", base, "--web", "", "--timeout", "0"]) == 0
    assert "web" not in capsys.readouterr().out


def test_ssr_check_is_skipped_when_empty(
    site: tuple[str, dict[str, Route]], capsys: pytest.CaptureFixture[str]
) -> None:
    base, _ = site
    assert run(base, "--ssr-path", "", "--ssr-expect", "") == 0
    assert "server-side" not in capsys.readouterr().out


def test_ssr_check_passes_when_the_marker_is_rendered(
    site: tuple[str, dict[str, Route]], capsys: pytest.CaptureFixture[str]
) -> None:
    base, _ = site
    assert run(base, "--ssr-path", "products", "--ssr-expect", 'data-testid="product-card"') == 0
    assert "ok    web server-side -> api" in capsys.readouterr().out


def test_ssr_check_fails_on_a_200_page_without_the_data(
    site: tuple[str, dict[str, Route]], capsys: pytest.CaptureFixture[str]
) -> None:
    # A streamed page whose server-side API call failed: 200, HTML, but no product cards.
    base, routes = site
    routes["/products"] = (200, "text/html", b"<html>Something went wrong</html>")
    assert run(base, "--ssr-path", "/products", "--ssr-expect", 'data-testid="product-card"') == 1
    assert "did the server-side API call fail" in capsys.readouterr().out


def test_ready_rejects_non_json() -> None:
    assert healthcheck.ready(healthcheck.Response(200, "text/html", b"<html>")) == "body is not JSON"
    assert (
        healthcheck.ready(healthcheck.Response(200, "application/json", json.dumps({"status": "ready"}).encode()))
        is None
    )


def test_ssr_check_accepts_a_json_route_handler(
    site: tuple[str, dict[str, Route]], capsys: pytest.CaptureFixture[str]
) -> None:
    # e.g. a Route Handler that fetches API_URL/readyz server-side and returns what it got.
    base, routes = site
    routes["/healthz/api"] = (200, "application/json", b'{"api":{"status":"ready"}}')
    assert run(base, "--ssr-path", "/healthz/api", "--ssr-expect", '"status":"ready"') == 0


def test_ssr_check_without_expect_requires_html(site: tuple[str, dict[str, Route]]) -> None:
    base, routes = site
    routes["/healthz/api"] = (200, "application/json", b"{}")
    assert run(base, "--ssr-path", "/healthz/api") == 1
