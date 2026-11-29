"""Auth races with real parallel transactions (committed_db + app.db.new_session + Barrier)."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.db import new_session, transaction
from app.errors import AppError
from app.services import auth
from app.services.auth import ClientContext
from tests.factories import make_user
from tests.factories.auth import last_token

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
CTX = ClientContext(ip="198.51.100.1")


def run_parallel(n: int, fn: Callable[[], str]) -> list[str]:
    """Run fn in n threads released together by a barrier; collect outcomes."""
    barrier = threading.Barrier(n)
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            outcome = fn()
        except AppError as exc:
            outcome = exc.code
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert len(results) == n
    return results


@pytest.mark.usefixtures("committed_db")
def test_concurrent_registration_with_same_email_creates_one_account() -> None:
    def attempt() -> str:
        with new_session() as s:
            auth.register(s, email="race@example.com", password="a long password", name="", ctx=CTX, now=NOW)
            return "ok"

    results = run_parallel(4, attempt)
    assert sorted(results) == ["email_taken"] * 3 + ["ok"]
    with new_session() as s:
        assert s.execute(text("SELECT count(*) FROM users WHERE email = 'race@example.com'")).scalar_one() == 1


@pytest.mark.usefixtures("committed_db")
def test_parallel_wrong_passwords_cannot_race_past_lockout() -> None:
    """Without the per-email advisory lock, all 10 guesses read "0 failures" and all get a try."""
    with transaction() as s:
        make_user(s, email="target@example.com")

    def guess() -> str:
        with new_session() as s:
            auth.login(s, email="target@example.com", password="guess", ctx=CTX, now=NOW)
            return "ok"

    results = run_parallel(10, guess)
    assert sorted(results) == ["account_locked"] * 5 + ["invalid_credentials"] * 5
    with new_session() as s:
        # 5 real failures; the 5 refused while locked are logged, not counted or audited.
        assert s.execute(text("SELECT count(*) FROM login_attempts")).scalar_one() == 5
        locked = text("SELECT count(*) FROM audit_log WHERE action = 'auth.login_locked'")
        assert s.execute(locked).scalar_one() == 0


@pytest.mark.usefixtures("committed_db")
def test_reset_token_used_concurrently_succeeds_once() -> None:
    with transaction() as s:
        make_user(s, email="bo@example.com")
        auth.forgot_password(s, email="bo@example.com", now=NOW)
        token = last_token(s, "bo@example.com", "reset_password")

    def reset() -> str:
        with new_session() as s:
            auth.reset_password(s, token=token, password="parallel new password", ctx=CTX, now=NOW)
            return "ok"

    results = run_parallel(4, reset)
    assert sorted(results) == ["ok"] + ["token_invalid"] * 3
    with new_session() as s:
        # Exactly one session was created by the winning reset, and nothing else is live.
        live = s.execute(text("SELECT count(*) FROM sessions WHERE revoked_at IS NULL")).scalar_one()
        assert live == 1
