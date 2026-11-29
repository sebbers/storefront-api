"""Tax SQL: rates with effective date ranges, the address lookup cache, the tax report.

Every value is a bound parameter. Effective ranges are stored as `daterange` in canonical
`[from, to)` form; rows expose them as `effective_from` (inclusive) and `effective_to`
(exclusive, NULL = open-ended).
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count

# ---------------------------------------------------------------- rows


@dataclass(frozen=True)
class TaxRateRow:
    id: int
    country: str
    region: str
    jurisdiction: str
    postal_code: str | None
    rate_bps: int
    effective_from: date | None
    effective_to: date | None
    created_at: datetime

    def audit_view(self) -> dict[str, Any]:
        return {
            "country": self.country,
            "region": self.region,
            "jurisdiction": self.jurisdiction,
            "postal_code": self.postal_code,
            "rate_bps": self.rate_bps,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
        }


@dataclass(frozen=True)
class TaxLookupRow:
    id: int
    address_hash: bytes
    jurisdiction: str
    rate_bps: int
    source: str
    fetched_at: datetime

    def audit_view(self) -> dict[str, Any]:
        return {
            "address_hash": self.address_hash.hex(),
            "jurisdiction": self.jurisdiction,
            "rate_bps": self.rate_bps,
            "source": self.source,
            "fetched_at": self.fetched_at,
        }


@dataclass(frozen=True)
class TaxReportRow:
    month: date
    jurisdiction: str
    currency: str
    order_count: int
    taxable_cents: int
    tax_cents: int
    refunded_tax_cents: int
    net_tax_cents: int


_RATE_COLUMNS = """
    id, country, region, jurisdiction, postal_code, rate_bps,
    lower(effective) AS effective_from, upper(effective) AS effective_to, created_at
"""

_LOOKUP_COLUMNS = "id, address_hash, jurisdiction, rate_bps, source, fetched_at"


def _rate(row: Row[Any]) -> TaxRateRow:
    return TaxRateRow(
        id=int(row.id),
        country=str(row.country),
        region=str(row.region),
        jurisdiction=str(row.jurisdiction),
        postal_code=row.postal_code,
        rate_bps=int(row.rate_bps),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        created_at=row.created_at,
    )


def _lookup(row: Row[Any]) -> TaxLookupRow:
    return TaxLookupRow(
        id=int(row.id),
        address_hash=bytes(row.address_hash),
        jurisdiction=str(row.jurisdiction),
        rate_bps=int(row.rate_bps),
        source=str(row.source),
        fetched_at=row.fetched_at,
    )


# ---------------------------------------------------------------- rates


def insert_rate(
    session: Session,
    *,
    country: str,
    region: str,
    jurisdiction: str,
    postal_code: str | None,
    rate_bps: int,
    effective_from: date,
    effective_to: date | None,
) -> TaxRateRow:
    row = session.execute(
        text(
            f"""
            INSERT INTO tax_rates (country, region, jurisdiction, postal_code, rate_bps, effective)
            VALUES (:country, :region, :jurisdiction, :postal, :rate,
                    daterange(CAST(:from AS date), CAST(:to AS date), '[)'))
            RETURNING {_RATE_COLUMNS}
            """
        ),
        {
            "country": country,
            "region": region,
            "jurisdiction": jurisdiction,
            "postal": postal_code,
            "rate": rate_bps,
            "from": effective_from,
            "to": effective_to,
        },
    ).one()
    return _rate(row)


def update_rate(
    session: Session,
    rate_id: int,
    *,
    country: str,
    region: str,
    jurisdiction: str,
    postal_code: str | None,
    rate_bps: int,
    effective_from: date | None,
    effective_to: date | None,
) -> TaxRateRow | None:
    row = session.execute(
        text(
            f"""
            UPDATE tax_rates
               SET country = :country, region = :region, jurisdiction = :jurisdiction,
                   postal_code = :postal, rate_bps = :rate,
                   effective = daterange(CAST(:from AS date), CAST(:to AS date), '[)')
             WHERE id = :id
            RETURNING {_RATE_COLUMNS}
            """
        ),
        {
            "id": rate_id,
            "country": country,
            "region": region,
            "jurisdiction": jurisdiction,
            "postal": postal_code,
            "rate": rate_bps,
            "from": effective_from,
            "to": effective_to,
        },
    ).first()
    return _rate(row) if row is not None else None


def get_rate(session: Session, rate_id: int, *, for_update: bool = False) -> TaxRateRow | None:
    lock = " FOR UPDATE" if for_update else ""
    row = session.execute(text(f"SELECT {_RATE_COLUMNS} FROM tax_rates WHERE id = :id{lock}"), {"id": rate_id}).first()
    return _rate(row) if row is not None else None


def delete_rate(session: Session, rate_id: int) -> bool:
    return execute_count(session, text("DELETE FROM tax_rates WHERE id = :id"), {"id": rate_id}) == 1


def find_rate_exact(
    session: Session, *, country: str, region: str, jurisdiction: str, effective_from: date, effective_to: date | None
) -> TaxRateRow | None:
    """The row for exactly this jurisdiction and range (the seed script's upsert key)."""
    row = session.execute(
        text(
            f"""
            SELECT {_RATE_COLUMNS} FROM tax_rates
             WHERE country = :country AND region = :region AND jurisdiction = :jurisdiction
               AND effective = daterange(CAST(:from AS date), CAST(:to AS date), '[)')
            """
        ),
        {
            "country": country,
            "region": region,
            "jurisdiction": jurisdiction,
            "from": effective_from,
            "to": effective_to,
        },
    ).first()
    return _rate(row) if row is not None else None


def list_rates(
    session: Session,
    *,
    country: str | None,
    region: str | None,
    jurisdiction: str | None,
    active_on: date | None,
    cursor: tuple[str, str, str, int] | None,
    limit: int,
) -> list[TaxRateRow]:
    """Ordered by (country, region, jurisdiction, id); keyset cursor on that tuple."""
    rows = session.execute(
        text(
            f"""
            SELECT {_RATE_COLUMNS} FROM tax_rates
             WHERE (CAST(:country AS text) IS NULL OR country = :country)
               AND (CAST(:region AS text) IS NULL OR region = :region)
               AND (CAST(:jurisdiction AS text) IS NULL OR jurisdiction = :jurisdiction)
               AND (CAST(:active_on AS date) IS NULL OR effective @> CAST(:active_on AS date))
               AND (CAST(:c_id AS bigint) IS NULL
                    OR (country, region, jurisdiction, id) > (:c_country, :c_region, :c_jurisdiction, :c_id))
             ORDER BY country, region, jurisdiction, id
             LIMIT :limit
            """
        ),
        {
            "country": country,
            "region": region,
            "jurisdiction": jurisdiction,
            "active_on": active_on,
            "c_country": cursor[0] if cursor else None,
            "c_region": cursor[1] if cursor else None,
            "c_jurisdiction": cursor[2] if cursor else None,
            "c_id": cursor[3] if cursor else None,
            "limit": limit,
        },
    ).all()
    return [_rate(r) for r in rows]


def find_postal_rate(session: Session, *, country: str, postal_code: str, on: date) -> TaxRateRow | None:
    """A rate keyed by postal code whose effective range contains `on`. If several
    jurisdictions share a ZIP, the oldest row wins (deterministic)."""
    row = session.execute(
        text(
            f"""
            SELECT {_RATE_COLUMNS} FROM tax_rates
             WHERE country = :country AND postal_code = :postal AND effective @> CAST(:on AS date)
             ORDER BY id
             LIMIT 1
            """
        ),
        {"country": country, "postal": postal_code, "on": on},
    ).first()
    return _rate(row) if row is not None else None


def find_region_rate(session: Session, *, country: str, region: str, on: date) -> TaxRateRow | None:
    """The region-wide rate (postal_code NULL) whose effective range contains `on`."""
    row = session.execute(
        text(
            f"""
            SELECT {_RATE_COLUMNS} FROM tax_rates
             WHERE country = :country AND region = :region AND postal_code IS NULL
               AND effective @> CAST(:on AS date)
             ORDER BY id
             LIMIT 1
            """
        ),
        {"country": country, "region": region, "on": on},
    ).first()
    return _rate(row) if row is not None else None


# ---------------------------------------------------------------- lookup cache


def get_lookup_by_hash(session: Session, address_hash: bytes) -> TaxLookupRow | None:
    row = session.execute(
        text(f"SELECT {_LOOKUP_COLUMNS} FROM tax_lookups WHERE address_hash = :h"), {"h": address_hash}
    ).first()
    return _lookup(row) if row is not None else None


def get_lookup(session: Session, lookup_id: int) -> TaxLookupRow | None:
    row = session.execute(text(f"SELECT {_LOOKUP_COLUMNS} FROM tax_lookups WHERE id = :id"), {"id": lookup_id}).first()
    return _lookup(row) if row is not None else None


def upsert_lookup(
    session: Session, *, address_hash: bytes, jurisdiction: str, rate_bps: int, source: str, fetched_at: datetime
) -> TaxLookupRow:
    row = session.execute(
        text(
            f"""
            INSERT INTO tax_lookups (address_hash, jurisdiction, rate_bps, source, fetched_at)
            VALUES (:h, :jurisdiction, :rate, :source, :fetched_at)
            ON CONFLICT (address_hash) DO UPDATE
               SET jurisdiction = EXCLUDED.jurisdiction, rate_bps = EXCLUDED.rate_bps,
                   source = EXCLUDED.source, fetched_at = EXCLUDED.fetched_at
            RETURNING {_LOOKUP_COLUMNS}
            """
        ),
        {"h": address_hash, "jurisdiction": jurisdiction, "rate": rate_bps, "source": source, "fetched_at": fetched_at},
    ).one()
    return _lookup(row)


def delete_lookup(session: Session, lookup_id: int) -> TaxLookupRow | None:
    row = session.execute(
        text(f"DELETE FROM tax_lookups WHERE id = :id RETURNING {_LOOKUP_COLUMNS}"), {"id": lookup_id}
    ).first()
    return _lookup(row) if row is not None else None


def list_lookups(
    session: Session, *, jurisdiction: str | None, cursor: tuple[datetime, int] | None, limit: int
) -> list[TaxLookupRow]:
    """Newest first: ordered by (fetched_at DESC, id DESC), keyset on that pair."""
    rows = session.execute(
        text(
            f"""
            SELECT {_LOOKUP_COLUMNS} FROM tax_lookups
             WHERE (CAST(:jurisdiction AS text) IS NULL OR jurisdiction = :jurisdiction)
               AND (CAST(:c_id AS bigint) IS NULL
                    OR (fetched_at, id) < (CAST(:c_at AS timestamptz), :c_id))
             ORDER BY fetched_at DESC, id DESC
             LIMIT :limit
            """
        ),
        {
            "jurisdiction": jurisdiction,
            "c_at": cursor[0] if cursor else None,
            "c_id": cursor[1] if cursor else None,
            "limit": limit,
        },
    ).all()
    return [_lookup(r) for r in rows]


# ---------------------------------------------------------------- report

# Tax collected by jurisdiction and month, from the order_items snapshots of paid orders.
#
# - "Paid" = paid_at is set (paid, partially_refunded, refunded). Days and months are in the
#   sale's jurisdiction zone: `tax_detail->>'tz'` as quote_tax recorded it (only zones in
#   :zones are trusted, so a bad value can't break the query), else UTC. The range keeps orders
#   whose local paid_at date is in [from_date, to_date]; [from_ts, to_ts) is a wider UTC
#   window that only lets the index narrow the scan.
# - Refunds: an order's succeeded refunds (capped at its total) are a fraction of what the
#   customer paid, and each line's tax is reduced by the same fraction, rounded half-up per line:
#   refunded_tax = round_half_up(line_tax * refunded / total). Numeric arithmetic, no overflow.
#   Refunds count against the month of the original sale, not the month of the refund.
# - Lines with no jurisdiction collected no tax and are left out.
_REPORT_SQL = text(
    """
    WITH zoned AS (
        SELECT o.id, o.currency, o.total_cents,
               o.paid_at AT TIME ZONE (
                   CASE WHEN o.tax_detail->>'tz' = ANY(CAST(:zones AS text[])) THEN o.tax_detail->>'tz'
                        ELSE 'UTC' END
               ) AS local_paid_at
          FROM orders o
         WHERE o.paid_at IS NOT NULL
           AND o.paid_at >= :from_ts AND o.paid_at < :to_ts
    ),
    paid AS (
        SELECT id, currency, total_cents, CAST(date_trunc('month', local_paid_at) AS date) AS month
          FROM zoned
         WHERE CAST(local_paid_at AS date) BETWEEN :from_date AND :to_date
    ),
    refunded AS (
        SELECT p.order_id, SUM(r.amount_cents) AS amount_cents
          FROM refunds r
          JOIN payments p ON p.id = r.payment_id
         WHERE r.status = 'succeeded'
           AND p.order_id IN (SELECT id FROM paid)
         GROUP BY p.order_id
    ),
    lines AS (
        SELECT paid.month, oi.tax_jurisdiction AS jurisdiction, paid.currency, paid.id AS order_id,
               oi.unit_amount_cents * oi.quantity - oi.discount_cents AS taxable_cents,
               oi.tax_cents,
               CASE
                   WHEN paid.total_cents = 0 OR rf.amount_cents IS NULL THEN 0
                   ELSE CAST(floor(
                       (CAST(oi.tax_cents AS numeric) * LEAST(rf.amount_cents, paid.total_cents) * 2
                        + paid.total_cents)
                       / (CAST(paid.total_cents AS numeric) * 2)) AS bigint)
               END AS refunded_tax_cents
          FROM paid
          JOIN order_items oi ON oi.order_id = paid.id
          LEFT JOIN refunded rf ON rf.order_id = paid.id
         WHERE oi.tax_jurisdiction IS NOT NULL
    )
    SELECT month, jurisdiction, currency,
           COUNT(DISTINCT order_id) AS order_count,
           SUM(taxable_cents) AS taxable_cents,
           SUM(tax_cents) AS tax_cents,
           SUM(refunded_tax_cents) AS refunded_tax_cents,
           SUM(tax_cents) - SUM(refunded_tax_cents) AS net_tax_cents
      FROM lines
     GROUP BY month, jurisdiction, currency
     ORDER BY month, jurisdiction, currency
    """
)


def tax_report(
    session: Session,
    *,
    from_date: date,
    to_date: date,
    from_ts: datetime,
    to_ts: datetime,
    zones: list[str],
) -> list[TaxReportRow]:
    rows = session.execute(
        _REPORT_SQL,
        {"from_date": from_date, "to_date": to_date, "from_ts": from_ts, "to_ts": to_ts, "zones": zones},
    ).all()
    return [
        TaxReportRow(
            month=r.month,
            jurisdiction=str(r.jurisdiction),
            currency=str(r.currency),
            order_count=int(r.order_count),
            taxable_cents=int(r.taxable_cents),
            tax_cents=int(r.tax_cents),
            refunded_tax_cents=int(r.refunded_tax_cents),
            net_tax_cents=int(r.net_tax_cents),
        )
        for r in rows
    ]
