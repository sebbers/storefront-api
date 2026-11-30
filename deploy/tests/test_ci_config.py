"""CI runs these deploy tooling tests too, not only the deploy workflow right before shipping."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _job(workflow: str, name: str) -> str:
    """The text of one job of a workflow (jobs are the two-space-indented keys under jobs:)."""
    lines = workflow.split("jobs:", 1)[1].splitlines()
    start = next(i for i, line in enumerate(lines) if line == f"  {name}:")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("  ") and lines[i][2] != " "), None)
    return "\n".join(lines[start:end])


def test_ci_backend_job_runs_the_deploy_tests() -> None:
    backend = _job((ROOT / ".github/workflows/ci.yml").read_text(), "backend")
    assert "uv run pytest deploy/tests" in backend
