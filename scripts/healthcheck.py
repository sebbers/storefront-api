"""Smoke-check a deployed Tillset: the API, the web app, and the proxy between them.

    python -m scripts.healthcheck                                  # https://api.tillset.com + https://tillset.com
    python -m scripts.healthcheck --api http://localhost:8080 --web http://localhost:3000 --no-metrics-check

Checks, each retried until --timeout (a fresh deploy can take a little while to pass Fly's own
health check and start receiving traffic):

1. API GET /readyz is 200 with {"status": "ready"} (database reachable, migrations at head).
2. API GET /healthz is 200.
3. Web GET / is 200 and HTML.
4. Web GET /api/v1/catalog/categories is 200 JSON: the web app's /api proxy reaches the API
   over the private network. (A broken API_URL baked into the web build fails here and
   nowhere else.)
5. API GET /metrics is 404: production serves metrics on the private port only.

Exits 0 when all pass, 1 otherwise, printing one line per check. Standard library only, so it
runs anywhere Python 3.13 is (GitHub Actions, a laptop) without `uv sync`.
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

USER_AGENT = "tillset-healthcheck/1"


@dataclass(frozen=True)
class Response:
    status: int
    content_type: str
    body: bytes


def fetch(url: str, timeout: float = 10.0) -> Response:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return Response(res.status, res.headers.get("Content-Type", ""), res.read(256 * 1024))
    except urllib.error.HTTPError as exc:
        return Response(exc.code, exc.headers.get("Content-Type", "") if exc.headers else "", exc.read(64 * 1024))


Check = Callable[[Response], str | None]  # None = pass, else the reason it failed


def ready(res: Response) -> str | None:
    if res.status != 200:
        return f"status {res.status}: {res.body[:200].decode(errors='replace')}"
    try:
        status = json.loads(res.body).get("status")
    except ValueError:
        return "body is not JSON"
    return None if status == "ready" else f"status field is {status!r}"


def ok(res: Response) -> str | None:
    return None if res.status == 200 else f"status {res.status}"


def html(res: Response) -> str | None:
    if res.status != 200:
        return f"status {res.status}"
    return None if "text/html" in res.content_type else f"content-type {res.content_type!r}"


def json_list(res: Response) -> str | None:
    if res.status != 200:
        return f"status {res.status}: {res.body[:200].decode(errors='replace')}"
    try:
        body = json.loads(res.body)
    except ValueError:
        return f"body is not JSON (content-type {res.content_type!r})"
    return None if isinstance(body, list) else f"expected a JSON list, got {type(body).__name__}"


def not_found(res: Response) -> str | None:
    return None if res.status == 404 else f"status {res.status}: /metrics must not be public"


def run(name: str, url: str, check: Check, *, deadline: float, interval: float) -> bool:
    attempt = 0
    while True:
        attempt += 1
        try:
            reason = check(fetch(url))
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            reason = f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"
        if reason is None:
            print(f"ok    {name}  {url}")
            return True
        if time.monotonic() + interval > deadline:
            print(f"FAIL  {name}  {url}  ({reason}; {attempt} attempts)")
            return False
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--api", default="https://api.tillset.com", help="API base URL")
    parser.add_argument("--web", default="https://tillset.com", help="web base URL ('' skips the web checks)")
    parser.add_argument("--timeout", type=float, default=180.0, help="seconds to keep retrying, in total")
    parser.add_argument("--interval", type=float, default=5.0, help="seconds between attempts")
    parser.add_argument("--no-metrics-check", action="store_true", help="skip the /metrics-is-private check")
    args = parser.parse_args(argv)

    api, web = args.api.rstrip("/"), args.web.rstrip("/")
    checks: list[tuple[str, str, Check]] = [
        ("api readyz", f"{api}/readyz", ready),
        ("api healthz", f"{api}/healthz", ok),
    ]
    if web:
        checks += [
            ("web home", f"{web}/", html),
            ("web -> api proxy", f"{web}/api/v1/catalog/categories", json_list),
        ]
    if not args.no_metrics_check:
        checks.append(("metrics private", f"{api}/metrics", not_found))

    deadline = time.monotonic() + args.timeout
    results = [run(name, url, check, deadline=deadline, interval=args.interval) for name, url, check in checks]
    if all(results):
        print("all checks passed")
        return 0
    print(f"{results.count(False)} of {len(results)} checks FAILED", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
