import pytest
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient

from app import main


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
    head = main.migrations_head()
    assert head is not None
    assert res.json() == {"status": "ready", "current": head, "expected": head}


def test_readyz_names_both_revisions_when_the_database_is_not_at_this_codes_head(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Head equality: a database behind the code, or ahead of it (the old release after a
    migration), is not ready, and the body says which revision is which."""
    current = main.migrations_head()
    monkeypatch.setattr(main, "migrations_head", lambda: "9999_newer_code")
    res = client.get("/readyz")
    assert res.status_code == 503
    assert res.json() == {"status": "migrations_pending", "current": current, "expected": "9999_newer_code"}


def test_readyz_reads_the_migration_scripts_once_per_process(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe every few seconds must not parse every migration file each time."""
    main.migrations_head()  # warm, as the first probe does

    def no_disk_reads(*args: object, **kwargs: object) -> ScriptDirectory:
        raise AssertionError("migration scripts read again")

    monkeypatch.setattr(ScriptDirectory, "from_config", no_disk_reads)
    for _ in range(3):
        assert client.get("/readyz").status_code == 200
