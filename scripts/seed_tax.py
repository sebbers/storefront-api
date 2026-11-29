"""SAMPLE California sales tax rates for the demo. NOT AUTHORITATIVE.

    uv run python -m scripts.seed_tax

These numbers are illustrative demo data, loosely modelled on California's structure (a
statewide base rate plus district add-ons that vary by ZIP). They are not current, complete or
official rates and must never be used to collect real tax. Load real rates from the tax
authority or a rate service before going live.

- One statewide row (region CA, no postal code) at 7.25%: the "table" lookup.
- A handful of district rows keyed by ZIP: the "postal_fallback" lookup.
- All rows are effective from 2025-01-01, open-ended.

Idempotent: a row is matched on (country, region, jurisdiction, effective range). A match with
the same values is left alone; a match with a different rate or ZIP is updated; anything else
is inserted. Rerunning changes nothing. Refuses to run with ENV=prod unless --force is given.

Note: rates are whole basis points (the schema's resolution), so a rate with a thousandth of a
percent can't be stored exactly. San Francisco's sample rate is 8.625%; it is stored as 862 bps
(8.62%), rounded down so a demo never over-collects.
"""

import argparse
import sys
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import transaction
from app.repositories import tax as repo

SAMPLE_LABEL = "SAMPLE demo data, not authoritative tax rates"
EFFECTIVE_FROM = date(2025, 1, 1)


@dataclass(frozen=True)
class SampleRate:
    jurisdiction: str
    rate_bps: int
    postal_code: str | None = None


SAMPLE_RATES: tuple[SampleRate, ...] = (
    SampleRate("California (statewide base) [sample]", 725),
    SampleRate("San Francisco [sample]", 862, "94102"),  # 8.625% rounded down to whole bps
    SampleRate("Los Angeles [sample]", 950, "90012"),
    SampleRate("Oakland [sample]", 1025, "94612"),
    SampleRate("San Diego [sample]", 775, "92101"),
    SampleRate("Sacramento [sample]", 875, "95814"),
    SampleRate("Palo Alto [sample]", 925, "94301"),
)


@dataclass
class Summary:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    rows: list[str] = field(default_factory=list)


def format_bps(bps: int) -> str:
    """725 -> "7.25%" with integer arithmetic."""
    return f"{bps // 100}.{bps % 100:02d}%"


def seed(session: Session) -> Summary:
    summary = Summary()
    for r in SAMPLE_RATES:
        existing = repo.find_rate_exact(
            session,
            country="US",
            region="CA",
            jurisdiction=r.jurisdiction,
            effective_from=EFFECTIVE_FROM,
            effective_to=None,
        )
        if existing is None:
            repo.insert_rate(
                session,
                country="US",
                region="CA",
                jurisdiction=r.jurisdiction,
                postal_code=r.postal_code,
                rate_bps=r.rate_bps,
                effective_from=EFFECTIVE_FROM,
                effective_to=None,
            )
            summary.inserted += 1
        elif (existing.rate_bps, existing.postal_code) != (r.rate_bps, r.postal_code):
            repo.update_rate(
                session,
                existing.id,
                country="US",
                region="CA",
                jurisdiction=r.jurisdiction,
                postal_code=r.postal_code,
                rate_bps=r.rate_bps,
                effective_from=EFFECTIVE_FROM,
                effective_to=None,
            )
            summary.updated += 1
        else:
            summary.unchanged += 1
        where = f"ZIP {r.postal_code}" if r.postal_code else "statewide"
        summary.rows.append(f"  {r.jurisdiction:<40} {where:<10} {format_bps(r.rate_bps):>7}")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Load {SAMPLE_LABEL} for California")
    parser.add_argument("--force", action="store_true", help="allow running with ENV=prod")
    args = parser.parse_args(argv)
    if get_settings().env == "prod" and not args.force:
        print("Refusing to load sample tax rates into a production database (--force to override)", file=sys.stderr)
        return 2
    with transaction() as session:
        s = seed(session)
    print(f"Loaded {SAMPLE_LABEL}:")
    print("\n".join(s.rows))
    print(f"Inserted {s.inserted}, updated {s.updated}, unchanged {s.unchanged}.")
    print("WARNING: these are illustrative demo rates. Do not use them to collect real sales tax.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
