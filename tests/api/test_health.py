from fastapi.testclient import TestClient


def test_healthz(client: TestClient) -> None:
    res = client.get("/healthz")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_request_id_is_echoed(client: TestClient) -> None:
    res = client.get("/healthz", headers={"X-Request-Id": "abc123"})
    assert res.headers["X-Request-Id"] == "abc123"


def test_request_id_is_generated(client: TestClient) -> None:
    res = client.get("/healthz")
    assert len(res.headers["X-Request-Id"]) == 32


def test_readyz_reports_ready_when_migrated(client: TestClient) -> None:
    res = client.get("/readyz")
    assert res.status_code == 200
    assert res.json() == {"status": "ready"}
