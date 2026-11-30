"""deploy/entrypoint.sh and deploy/release.sh, run with /bin/sh as the image runs them."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHOW = 'printf "%s\\n" "$DATABASE_URL" "$PWD" "$PYTHONPATH"'


def entrypoint(*cmd: str, env: dict[str, str], cwd: Path, root: Path = ROOT) -> list[str]:
    out = subprocess.run(
        ["/bin/sh", str(root / "deploy" / "entrypoint.sh"), *cmd],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.splitlines()


def base_env(**extra: str) -> dict[str, str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}
    env.update(extra)
    return env


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgres://u:p@h:5432/db?sslmode=require", "postgresql+psycopg://u:p@h:5432/db?sslmode=require"),
        ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
        ("postgresql+psycopg2://u:p@h/db", "postgresql+psycopg2://u:p@h/db"),
        # A password containing the scheme text must survive: only the prefix is rewritten.
        ("postgres://u:postgres%3A%2F%2Fx@h/db", "postgresql+psycopg://u:postgres%3A%2F%2Fx@h/db"),
    ],
)
def test_entrypoint_rewrites_only_the_scheme(given: str, expected: str, tmp_path: Path) -> None:
    url, _, _ = entrypoint("sh", "-c", SHOW, env=base_env(DATABASE_URL=given), cwd=tmp_path)
    assert url == expected


def test_entrypoint_leaves_an_unset_url_empty(tmp_path: Path) -> None:
    url, _, _ = entrypoint("sh", "-c", SHOW, env=base_env(), cwd=tmp_path)
    assert url == ""


def test_entrypoint_runs_from_the_project_root_with_it_on_pythonpath(tmp_path: Path) -> None:
    # As in `fly ssh console -C "/app/deploy/entrypoint.sh ..."`: started from another directory.
    _, pwd, pythonpath = entrypoint("sh", "-c", SHOW, env=base_env(PYTHONPATH="/extra"), cwd=tmp_path)
    assert Path(pwd).resolve() == ROOT.resolve()
    assert pythonpath.split(":") == [str(ROOT.resolve()), "/extra"]


def test_entrypoint_resolves_project_modules_from_elsewhere(tmp_path: Path) -> None:
    # `python -m scripts.<x>` from outside /app, with a PATH that lacks the venv: the failure
    # mode the entrypoint exists to prevent. `python` must resolve to the project's venv.
    if not (ROOT / ".venv" / "bin" / "python").exists():
        pytest.skip("no project venv (uv sync)")
    lines = entrypoint(
        "python",
        "-c",
        "import sys, scripts.healthcheck, deploy.serve, uvicorn; print(sys.prefix)",
        env=base_env(),
        cwd=tmp_path,
    )
    assert Path(lines[0]).resolve() == (ROOT / ".venv").resolve()


def test_entrypoint_execs_and_propagates_the_exit_status(tmp_path: Path) -> None:
    res = subprocess.run(
        ["/bin/sh", str(ROOT / "deploy" / "entrypoint.sh"), "sh", "-c", "exit 7"],
        env=base_env(),
        cwd=tmp_path,
    )
    assert res.returncode == 7


@pytest.fixture
def fake_root(tmp_path: Path) -> Path:
    """A copy of the deploy scripts under a fake project root whose venv has a fake `alembic`
    that prints what it was called with."""
    root = tmp_path / "app"
    (root / "deploy").mkdir(parents=True)
    for name in ("entrypoint.sh", "release.sh"):
        shutil.copy2(ROOT / "deploy" / name, root / "deploy" / name)
    (root / "alembic.ini").write_text("")
    bin_dir = root / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    alembic = bin_dir / "alembic"
    alembic.write_text('#!/bin/sh\nprintf "%s\\n" "PGOPTIONS=$PGOPTIONS" "URL=$DATABASE_URL" "PWD=$PWD" "$@"\n')
    alembic.chmod(0o755)
    return root


def release(root: Path, cwd: Path, **env: str) -> list[str]:
    out = subprocess.run(
        ["/bin/sh", str(root / "deploy" / "release.sh")],
        env=base_env(**env),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.splitlines()


def test_release_runs_alembic_with_lock_and_statement_timeouts(fake_root: Path, tmp_path: Path) -> None:
    lines = release(fake_root, tmp_path, DATABASE_URL="postgres://u:p@h/db")
    assert lines[0].startswith("release: alembic upgrade head")
    assert "PGOPTIONS=-c lock_timeout=5s -c statement_timeout=120s" in lines
    # Through the entrypoint: scheme rewritten, run from the root, explicit config.
    assert "URL=postgresql+psycopg://u:p@h/db" in lines
    assert f"PWD={fake_root.resolve()}" in lines
    assert lines[-4:] == ["-c", str(fake_root.resolve() / "alembic.ini"), "upgrade", "head"]


def test_release_timeouts_can_be_overridden_and_existing_pgoptions_kept(fake_root: Path, tmp_path: Path) -> None:
    lines = release(
        fake_root,
        tmp_path,
        MIGRATION_LOCK_TIMEOUT="2s",
        MIGRATION_STATEMENT_TIMEOUT="10min",
        PGOPTIONS="-c search_path=public",
    )
    assert "PGOPTIONS=-c lock_timeout=2s -c statement_timeout=10min -c search_path=public" in lines


def test_release_command_and_image_agree() -> None:
    """fly.toml's release_command is a file the Dockerfile copies into the image, executable."""
    import tomllib

    fly = tomllib.loads((ROOT / "fly.toml").read_text())
    cmd = fly["deploy"]["release_command"].split()
    assert cmd[0] == "/app/deploy/release.sh"
    dockerfile = (ROOT / "Dockerfile").read_text()
    copy_line = next(line for line in dockerfile.splitlines() if line.startswith("COPY deploy/"))
    for name in ("entrypoint.sh", "release.sh", "serve.py"):
        assert f"deploy/{name}" in copy_line
    for name in ("entrypoint.sh", "release.sh"):
        assert os.access(ROOT / "deploy" / name, os.X_OK), f"deploy/{name} must be executable (git mode 755)"
