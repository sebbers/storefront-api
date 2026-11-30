"""Tests for the deploy tooling: deploy/*.sh, deploy/serve.py, scripts/healthcheck.py, fly.toml.

They live here, not in tests/, because the deploy track owns deploy/**. pyproject's testpaths is
["tests"], so a plain `uv run pytest` doesn't collect them: run `uv run pytest deploy/tests`
(the deploy workflow does, and docs/deploy.md asks for it to join CI). No database needed.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
