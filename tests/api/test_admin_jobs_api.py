"""Admin job queue: list, detail, retry a dead job, stats."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock, get_clock
from tests.factories import make_user
from tests.factories.auth import last_token, no_rate_limits  # noqa: F401  (fixture)
from tests.factories.ops import T0, audit_rows, login_admin, make_job

API = "/api/v1/admin"


def test_list_filters_and_paginates(client: TestClient, db: Session) -> None:
    a = make_job(db, kind="send_email", status="succeeded")
    b = make_job(db, kind="send_email", status="dead", last_error="smtp down", attempts=5)
    c = make_job(db, kind="process_webhook", status="queued")
    login_admin(client, db)

    def ids(**params: object) -> list[int]:
        res = client.get(f"{API}/jobs", params={"limit": 100, **params})
        assert res.status_code == 200, res.text
        return [j["id"] for j in res.json()["items"]]

    assert ids()[:3] == [c, b, a]
    assert ids(status="dead") == [b]
    assert ids(kind="send_email") == [b, a]
    assert ids(kind="send_email", status="succeeded") == [a]
    page = client.get(f"{API}/jobs", params={"kind": "send_email", "limit": 1}).json()
    assert [j["id"] for j in page["items"]] == [b]
    rest = client.get(f"{API}/jobs", params={"kind": "send_email", "limit": 1, "after": page["next_cursor"]}).json()
    assert [j["id"] for j in rest["items"]] == [a] and rest["next_cursor"] is None
    assert client.get(f"{API}/jobs", params={"status": "exploded"}).status_code == 422
    assert client.get(f"{API}/jobs", params={"after": "zzz"}).status_code == 400


def test_detail(client: TestClient, db: Session) -> None:
    job = make_job(db, kind="send_email", status="dead", payload={"template": "receipt"}, last_error="x")
    login_admin(client, db)
    res = client.get(f"{API}/jobs/{job}")
    assert res.status_code == 200, res.text
    d = res.json()
    assert (d["kind"], d["status"], d["payload"], d["last_error"]) == (
        "send_email",
        "dead",
        {"template": "receipt"},
        "x",
    )
    assert client.get(f"{API}/jobs/999999999").json()["error"]["code"] == "job_not_found"


def test_retry_dead_job(client: TestClient, db: Session) -> None:
    job = make_job(db, status="dead", attempts=5, last_error="smtp down")
    admin = login_admin(client, db)
    res = client.post(f"{API}/jobs/{job}/retry")
    assert res.status_code == 200, res.text
    d = res.json()
    assert (d["status"], d["attempts"], d["last_error"], d["finished_at"]) == ("queued", 0, None, None)
    (row,) = audit_rows(db, "job.retry")
    assert (row.actor_id, row.entity_type, row.entity_id) == (admin, "job", job)
    assert row.before == {"status": "dead", "attempts": 5, "last_error": "smtp down"}


def test_retry_refuses_jobs_that_are_not_dead(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    for status in ("queued", "running", "succeeded"):
        job = make_job(db, status=status)
        res = client.post(f"{API}/jobs/{job}/retry")
        assert res.status_code == 409 and res.json()["error"]["code"] == "job_not_retryable"
        assert db.execute(text("SELECT status FROM jobs WHERE id = :id"), {"id": job}).scalar_one() == status
    assert audit_rows(db, "job.retry") == []
    assert client.post(f"{API}/jobs/999999999/retry").status_code == 404


def test_stats(client: TestClient, db: Session) -> None:
    db.execute(text("DELETE FROM jobs"))
    now = datetime(2026, 11, 1, 13, 0, tzinfo=UTC)
    oldest = make_job(db, kind="send_email", status="queued", run_at=T0)  # due for an hour
    make_job(db, kind="send_email", status="queued", run_at=T0 + timedelta(minutes=30))
    make_job(db, kind="send_email", status="queued", run_at=now + timedelta(hours=1))  # not due yet
    make_job(db, kind="send_email", status="dead")
    make_job(db, kind="process_webhook", status="running", run_at=now)
    make_job(db, kind="process_webhook", status="succeeded")
    login_admin(client, db)
    client.app.dependency_overrides[get_clock] = lambda: FrozenClock(now)  # type: ignore[attr-defined]

    res = client.get(f"{API}/jobs/stats")
    assert res.status_code == 200, res.text
    s = res.json()
    assert s["total"] == 6
    assert s["by_status"] == {"queued": 3, "running": 1, "succeeded": 1, "failed": 0, "dead": 1}
    assert s["by_kind"] == [
        {
            "kind": "process_webhook",
            "total": 2,
            "counts": {"queued": 0, "running": 1, "succeeded": 1, "failed": 0, "dead": 0},
        },
        {
            "kind": "send_email",
            "total": 4,
            "counts": {"queued": 3, "running": 0, "succeeded": 0, "failed": 0, "dead": 1},
        },
    ]
    assert s["oldest_queued_job_id"] == oldest and s["oldest_queued_age_seconds"] == 3600


def test_stats_empty_queue(client: TestClient, db: Session) -> None:
    db.execute(text("DELETE FROM jobs"))
    login_admin(client, db)
    s = client.get(f"{API}/jobs/stats").json()
    assert s["total"] == 0 and s["by_kind"] == []
    assert s["oldest_queued_job_id"] is None and s["oldest_queued_age_seconds"] is None


def test_reset_password_job_detail_does_not_leak_the_token(
    client: TestClient,
    db: Session,
    no_rate_limits: None,  # noqa: F811
) -> None:
    """Any admin (or the admin MCP token) can read jobs, and reads are not audited, so the
    plaintext reset token in a send_email job's link must never come back."""
    make_user(db, email="victim@jobs-api.test", role="admin")
    assert client.post("/api/v1/auth/forgot-password", json={"email": "victim@jobs-api.test"}).status_code == 200
    token = last_token(db, "victim@jobs-api.test", "reset_password")
    job = db.execute(
        text("SELECT id FROM jobs WHERE kind = 'send_email' AND payload->>'template' = 'reset_password'")
    ).scalar_one()
    login_admin(client, db)

    res = client.get(f"{API}/jobs/{job}")
    assert res.status_code == 200, res.text
    assert token not in res.text
    context = res.json()["payload"]["context"]
    assert context["url"] == "[redacted]"
    assert res.json()["payload"]["to"] == "victim@jobs-api.test"

    # The same payload through retry (which returns the detail) stays redacted.
    db.execute(text("UPDATE jobs SET status = 'dead' WHERE id = :id"), {"id": job})
    retried = client.post(f"{API}/jobs/{job}/retry")
    assert retried.status_code == 200 and token not in retried.text
    # The row itself is untouched: the worker still sends the real link.
    stored = db.execute(text("SELECT payload FROM jobs WHERE id = :id"), {"id": job}).scalar_one()
    assert token in stored["context"]["url"]


def test_detail_redacts_every_email_link_but_keeps_other_fields(client: TestClient, db: Session) -> None:
    job = make_job(
        db,
        kind="send_email",
        payload={
            "to": "a@b.test",
            "template": "verify_email",
            "context": {"url": "https://app/verify-email/secret-token", "name": "Ann", "token": "t"},
        },
    )
    other = make_job(db, kind="process_webhook", payload={"webhook_event_id": 7, "url": "kept"})
    login_admin(client, db)
    payload = client.get(f"{API}/jobs/{job}").json()["payload"]
    assert payload["context"] == {"url": "[redacted]", "name": "Ann", "token": "[redacted]"}
    assert client.get(f"{API}/jobs/{other}").json()["payload"] == {"webhook_event_id": 7, "url": "kept"}
