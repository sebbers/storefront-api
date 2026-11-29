"""GET /metrics: exposition format, route-template labels, the switch, and the live job gauges."""

import re
from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import prometheus
from app.config import get_settings
from app.db import new_session
from app.main import create_app


def samples(body: str, name: str) -> list[tuple[dict[str, str], float]]:
    out = []
    for family in text_string_to_metric_families(body):
        for s in family.samples:
            if s.name == name:
                out.append((s.labels, s.value))
    return out


def value(body: str, name: str, **labels: str) -> float:
    for got, v in samples(body, name):
        if all(got.get(k) == want for k, want in labels.items()):
            return v
    return 0.0


def test_metrics_is_prometheus_text(client: TestClient) -> None:
    res = client.get("/metrics")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/plain")
    assert "# TYPE storefront_http_requests_total counter" in res.text
    assert "# TYPE storefront_http_request_duration_seconds histogram" in res.text
    assert "storefront_jobs_scrape_error" in res.text


def test_requests_are_labelled_by_route_template_not_path(client: TestClient, db: Session) -> None:
    before = value(
        client.get("/metrics").text,
        "storefront_http_requests_total",
        method="GET",
        route="/api/v1/catalog/products/{slug}",
        status="404",
    )
    for slug in ("does-not-exist-1", "does-not-exist-2", "does-not-exist-3"):
        assert client.get(f"/api/v1/catalog/products/{slug}").status_code == 404
    body = client.get("/metrics").text
    after = value(
        body, "storefront_http_requests_total", method="GET", route="/api/v1/catalog/products/{slug}", status="404"
    )
    assert after - before == 3
    assert "does-not-exist" not in body
    bucket_count = value(
        body,
        "storefront_http_request_duration_seconds_count",
        method="GET",
        route="/api/v1/catalog/products/{slug}",
        status="404",
    )
    assert bucket_count >= 3


def test_success_and_status_labels(client: TestClient, db: Session) -> None:
    before = value(
        client.get("/metrics").text,
        "storefront_http_requests_total",
        method="GET",
        route="/api/v1/catalog/categories",
        status="200",
    )
    client.get("/api/v1/catalog/categories")
    body = client.get("/metrics").text
    assert (
        value(body, "storefront_http_requests_total", method="GET", route="/api/v1/catalog/categories", status="200")
        == before + 1
    )


def test_unmatched_paths_share_one_label(client: TestClient) -> None:
    for i in range(3):
        client.get(f"/wp-admin/{i}/setup.php")
    body = client.get("/metrics").text
    assert value(body, "storefront_http_requests_total", method="GET", route="unmatched", status="404") >= 3
    assert "wp-admin" not in body


def test_odd_methods_are_bucketed(client: TestClient) -> None:
    prometheus.observe_request("BREW", "unmatched", 405, 0.001)
    body = client.get("/metrics").text
    assert value(body, "storefront_http_requests_total", method="OTHER", route="unmatched", status="405") >= 1
    assert 'method="BREW"' not in body


def test_label_sets_stay_low_cardinality(client: TestClient, db: Session) -> None:
    for i in range(20):
        client.get(f"/api/v1/catalog/products/nope-{i}")
        client.get("/api/v1/catalog/products", params={"q": f"term {i}"})
    body = client.get("/metrics").text
    routes = {labels["route"] for labels, _ in samples(body, "storefront_http_requests_total")}
    assert all(r == "unmatched" or r.startswith("/") for r in routes)
    assert not any(re.search(r"nope-\d", r) for r in routes)
    for labels, _ in samples(body, "storefront_http_requests_total"):
        assert set(labels) == {"method", "route", "status"}


def test_metrics_route_is_not_in_the_public_contract(client: TestClient) -> None:
    # An ops endpoint: served in dev/test, but not part of the OpenAPI contract the frontend
    # (and storefront-contracts' check) is generated from.
    assert client.get("/metrics").status_code == 200
    assert "/metrics" not in client.get("/api/v1/openapi.json").json()["paths"]


# ---------------------------------------------------------------- production: private listener


@pytest.fixture
def prod(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str, object]]:
    """ENV=prod with prometheus_client's server replaced by a recorder (no port is bound)."""
    started: list[tuple[int, str, object]] = []

    def fake_server(port: int, addr: str = "0.0.0.0", registry: object = None) -> None:
        started.append((port, addr, registry))

    monkeypatch.setattr(get_settings(), "env", "prod")
    monkeypatch.setattr(prometheus, "start_http_server", fake_server)
    monkeypatch.setattr(prometheus, "_internal_started", False)
    return started


def test_prod_has_no_public_metrics_route(prod: list[tuple[int, str, object]], db: Session) -> None:
    with TestClient(create_app()) as c:
        assert c.get("/metrics").status_code == 404
        assert "/metrics" not in c.get("/api/v1/openapi.json").json()["paths"]
        # Requests are still counted, for the private listener to report.
        before = value(prometheus.render().decode(), "storefront_http_requests_total", route="/healthz", status="200")
        assert c.get("/healthz").status_code == 200
        after = value(prometheus.render().decode(), "storefront_http_requests_total", route="/healthz", status="200")
        assert after - before == 1
    assert prod == [(prometheus.INTERNAL_PORT, "::", prometheus.REGISTRY)]


def test_prod_starts_the_private_listener_once_per_process(prod: list[tuple[int, str, object]]) -> None:
    create_app()
    create_app()
    assert len(prod) == 1


def test_private_listener_serves_the_registry(monkeypatch: pytest.MonkeyPatch, committed_db: None) -> None:
    import socket

    import httpx

    monkeypatch.setattr(prometheus, "_internal_started", False)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert prometheus.serve_internal(port, "127.0.0.1")
    assert not prometheus.serve_internal(port, "127.0.0.1")  # second call is a no-op
    res = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=5)
    assert res.status_code == 200
    assert "storefront_http_requests_total" in res.text
    assert "storefront_jobs_scrape_error 0.0" in res.text


@pytest.fixture
def metrics_off(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(get_settings(), "metrics_enabled", False)
    with TestClient(create_app()) as c:
        yield c


def test_metrics_disabled_means_no_route(metrics_off: TestClient) -> None:
    assert metrics_off.get("/metrics").status_code == 404
    assert "/metrics" not in metrics_off.get("/api/v1/openapi.json").json()["paths"]


# ---------------------------------------------------------------- job gauges against real rows


def _insert_job(kind: str, status: str, *, run_at_offset: timedelta = timedelta(0)) -> None:
    with new_session() as s:
        s.execute(
            text(
                """
                INSERT INTO jobs (kind, status, run_at, locked_until, locked_by)
                VALUES (:k, :s, now() + :off, CASE WHEN :s = 'running' THEN now() + interval '1 minute' END,
                        CASE WHEN :s = 'running' THEN 'w1' END)
                """
            ),
            {"k": kind, "s": status, "off": run_at_offset},
        )
        s.commit()


def test_job_gauges_read_the_queue_at_scrape_time(committed_db: None) -> None:
    _insert_job("send_email", "queued", run_at_offset=timedelta(minutes=-10))
    _insert_job("send_email", "queued", run_at_offset=timedelta(minutes=-1))
    _insert_job("send_email", "queued", run_at_offset=timedelta(days=3))  # scheduled, not late
    _insert_job("send_email", "running")
    _insert_job("process_webhook", "dead")
    _insert_job("process_webhook", "succeeded")
    with TestClient(create_app()) as c:
        body = c.get("/metrics").text
    assert value(body, "storefront_jobs_scrape_error") == 0
    assert value(body, "storefront_jobs", kind="send_email", status="queued") == 3
    assert value(body, "storefront_jobs", kind="send_email", status="running") == 1
    assert value(body, "storefront_jobs", kind="process_webhook", status="dead") == 1
    assert not [lbl for lbl, _ in samples(body, "storefront_jobs") if lbl["status"] == "succeeded"]
    age = value(body, "storefront_jobs_oldest_queued_age_seconds", kind="send_email")
    assert 590 <= age <= 700
    assert not samples(body, "storefront_jobs_oldest_queued_age_seconds") or all(
        lbl["kind"] == "send_email" for lbl, _ in samples(body, "storefront_jobs_oldest_queued_age_seconds")
    )


@pytest.mark.parametrize(
    ("path", "template"),
    [
        ("/api/v1/account/orders/SF-12345", "/api/v1/account/orders/{number}"),
        ("/api/v1/account/orders", "/api/v1/account/orders"),
        ("/healthz", "/healthz"),
    ],
)
def test_route_template_includes_router_prefixes(client: TestClient, db: Session, path: str, template: str) -> None:
    client.get(path)
    body = client.get("/metrics").text
    assert value(body, "storefront_http_requests_total", method="GET", route=template) >= 1


def test_graphql_requests_are_labelled(client: TestClient, db: Session) -> None:
    client.post("/graphql", json={"query": "{ categories { slug } }"})
    body = client.get("/metrics").text
    assert value(body, "storefront_http_requests_total", method="POST", route="/graphql", status="200") >= 1


def test_worker_serves_its_counters_privately_in_prod_only(prod: list[tuple[int, str, object]]) -> None:
    from app.config import Settings
    from app.jobs import worker

    assert not worker.serve_metrics(Settings(env="dev"))
    assert not worker.serve_metrics(Settings(env="prod", metrics_enabled=False))
    assert prod == []
    assert worker.serve_metrics(Settings(env="prod"))
    assert prod == [(prometheus.INTERNAL_PORT, "::", prometheus.REGISTRY)]
