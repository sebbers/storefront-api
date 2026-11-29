"""scripts/seed_tax.py: sample California rates, idempotent, clearly labelled as demo data."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.schemas.common import Address
from app.services.tax_lookup import lookup
from scripts import seed_tax

NOW = datetime(2026, 6, 15, tzinfo=UTC)


def rate_rows(db: Session) -> list[tuple[str, str | None, int]]:
    rows = db.execute(text("SELECT jurisdiction, postal_code, rate_bps FROM tax_rates ORDER BY id")).all()
    return [(r.jurisdiction, r.postal_code, r.rate_bps) for r in rows]


def test_seed_loads_sample_rates(db: Session) -> None:
    summary = seed_tax.seed(db)
    assert (summary.inserted, summary.updated, summary.unchanged) == (len(seed_tax.SAMPLE_RATES), 0, 0)
    rows = rate_rows(db)
    assert ("California (statewide base) [sample]", None, 725) in rows
    assert ("San Francisco [sample]", "94102", 862) in rows
    assert ("Los Angeles [sample]", "90012", 950) in rows
    assert all("[sample]" in j for j, _, _ in rows)  # labelled in the data itself


def test_seed_is_idempotent(db: Session) -> None:
    seed_tax.seed(db)
    before = rate_rows(db)
    again = seed_tax.seed(db)
    assert (again.inserted, again.updated, again.unchanged) == (0, 0, len(seed_tax.SAMPLE_RATES))
    assert rate_rows(db) == before


def test_seed_updates_changed_sample_rates_in_place(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_tax.seed(db)
    changed = tuple(replace(r, rate_bps=951) if r.postal_code == "90012" else r for r in seed_tax.SAMPLE_RATES)
    monkeypatch.setattr(seed_tax, "SAMPLE_RATES", changed)
    summary = seed_tax.seed(db)
    assert (summary.inserted, summary.updated) == (0, 1)
    assert ("Los Angeles [sample]", "90012", 951) in rate_rows(db)
    assert len(rate_rows(db)) == len(changed)


def test_seeded_rates_drive_lookups(db: Session) -> None:
    seed_tax.seed(db)
    sf = lookup(db, Address(region="CA", postal_code="94102"), on=NOW.date(), now=NOW, service=None)
    fresno = lookup(db, Address(region="CA", postal_code="93721"), on=NOW.date(), now=NOW, service=None)
    assert sf is not None and (sf.source, sf.rate_bps) == ("postal_fallback", 862)
    assert fresno is not None and (fresno.source, fresno.rate_bps) == ("table", 725)


def test_rates_are_formatted_without_floats() -> None:
    assert [seed_tax.format_bps(b) for b in (725, 950, 1025, 5, 0)] == ["7.25%", "9.50%", "10.25%", "0.05%", "0.00%"]


def test_refuses_production_without_force(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(get_settings(), "env", "prod")
    assert seed_tax.main([]) == 2
    assert "Refusing" in capsys.readouterr().err


def test_module_says_it_is_sample_data() -> None:
    assert seed_tax.__doc__ is not None and "NOT AUTHORITATIVE" in seed_tax.__doc__
    assert "not authoritative" in seed_tax.SAMPLE_LABEL
