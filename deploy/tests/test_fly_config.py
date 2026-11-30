"""Invariants of storefront-api's fly.toml that `fly config validate` can't know about."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLY = tomllib.loads((ROOT / "fly.toml").read_text())
MPG_DEVELOPER_CONNECTIONS = 20


def test_connection_budget_fits_the_developer_plan() -> None:
    """One app and one worker process at full pool, the release command, and one full-pool
    `fly ssh` script (seed, create_admin) still leave room for psql: docs/deploy.md's table."""
    env = FLY["env"]
    per_process = int(env["DB_POOL_SIZE"]) + int(env["DB_MAX_OVERFLOW"])
    groups = len(FLY["processes"])
    steady = per_process * groups
    release = 1  # alembic, NullPool
    ssh_script = per_process
    psql = 1
    assert steady + release + ssh_script + psql <= MPG_DEVELOPER_CONNECTIONS, (steady, per_process)


def test_production_env() -> None:
    env = FLY["env"]
    assert env["ENV"] == "prod"
    assert env["TRUST_PROXY"] == "true"
    assert env["SESSION_COOKIE_SECURE"] == "true"
    assert env["PAYMENT_PROVIDER"] == "stripe"
    assert env["EMAIL_BACKEND"] == "resend"
    assert env["APP_URL"] == "https://tillset.com"
    for key in env:
        assert not any(word in key for word in ("SECRET", "TOKEN", "PASSWORD", "DATABASE_URL")), key


def test_http_service_is_app_only_and_always_on() -> None:
    http = FLY["http_service"]
    assert http["processes"] == ["app"]
    assert http["internal_port"] == 8080
    assert http["auto_stop_machines"] == "off"
    assert http["min_machines_running"] >= 1
    assert [c["path"] for c in http["checks"]] == ["/readyz"]


def test_every_group_has_a_check_and_metrics_stay_private() -> None:
    checked = set(FLY["http_service"]["processes"])
    for check in FLY.get("checks", {}).values():
        checked.update(check["processes"])
    assert checked == set(FLY["processes"])
    # 9091 is scraped privately; no public service may expose it.
    assert all(s.get("internal_port") != 9091 for s in FLY.get("services", []))
    assert FLY["http_service"]["internal_port"] != 9091
