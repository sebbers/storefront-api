"""Sales tax: the quote checkout and renewals call, and the admin tax console.

`quote_tax` keeps the contract signature. It resolves the billing address to a jurisdiction
and rate for `now`'s date in the jurisdiction's local time zone (app.domain.tax.tax_zone:
California rates change at Pacific midnight; UTC where we don't know the zone) via
app.services.tax_lookup, then taxes each line on
(subtotal - discount) with half-up rounding per line (app.domain.tax). No address, or no
rate for the address, means no tax.

Admin changes write an audit row in the same transaction. Overlapping effective ranges for one
jurisdiction are rejected by the exclusion constraint on tax_rates (C10); the service turns the
violation into a 409 `tax_rate_overlap` instead of checking first and racing.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app import audit
from app.domain.lines import PricedLine, TaxResult, no_tax
from app.domain.tax import TAX_ZONES, normalize_postal_code, normalize_region, tax_lines, tax_zone
from app.errors import AppError, Conflict, NotFound
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories import tax as repo
from app.schemas.common import Address, Page
from app.schemas.tax import (
    TaxLookupOut,
    TaxRateCreate,
    TaxRateOut,
    TaxRateUpdate,
    TaxReport,
    TaxReportRow,
)
from app.services import tax_lookup

MAX_REPORT_DAYS = 366 * 5

# ---------------------------------------------------------------- quoting


def quote_tax(
    session: Session,
    *,
    lines: list[PricedLine],
    line_discounts: list[int],
    address: Address | None,
    now: datetime,
) -> TaxResult:
    """Tax per line on (subtotal - discount), using the rate for the address on `now`'s local date."""
    if address is None:
        return no_tax(lines)
    zone = tax_zone(address.country, address.region)
    location = tax_lookup.lookup(session, address, on=tax_date(now, zone), now=now)
    if location is None:
        return no_tax(lines)
    taxes = tax_lines(lines, line_discounts, location.rate_bps)
    return TaxResult(
        line_tax=taxes.line_tax,
        line_rate_bps=taxes.line_rate_bps,
        jurisdiction=location.jurisdiction,
        detail={
            "source": location.source,
            "rate_bps": location.rate_bps,
            "jurisdiction": location.jurisdiction,
            "address_hash": location.address_hash.hex(),
            # The zone the rate date was taken in; the tax report files the sale by the month
            # of paid_at in this zone.
            "tz": zone,
        },
    )


def tax_date(now: datetime, zone: str = "UTC") -> date:
    """The calendar day in `zone` whose rates apply to a sale at `now` (naive `now` is UTC)."""
    aware = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return aware.astimezone(ZoneInfo(zone)).date()


# ---------------------------------------------------------------- shaping


def _rate_out(r: repo.TaxRateRow) -> TaxRateOut:
    return TaxRateOut.model_validate(r, from_attributes=True)


def _lookup_out(r: repo.TaxLookupRow, now: datetime) -> TaxLookupOut:
    expires_at = r.fetched_at + tax_lookup.CACHE_TTL
    return TaxLookupOut(
        id=r.id,
        address_hash=r.address_hash.hex(),
        jurisdiction=r.jurisdiction,
        rate_bps=r.rate_bps,
        source=tax_lookup.as_source(r.source),
        fetched_at=r.fetched_at,
        expires_at=expires_at,
        expired=expires_at <= now,
    )


def _overlap() -> Conflict:
    return Conflict(
        "tax_rate_overlap",
        "Another rate for this jurisdiction (same country and region) is already in effect for part of"
        " this date range. A jurisdiction name can hold only one rate per period, so one name can't"
        " cover several ZIP codes at once: give each ZIP-level rate its own jurisdiction name.",
        field="effective_from",
    )


def _invalid_range() -> AppError:
    return AppError("invalid_request", "effective_to must be after effective_from", field="effective_to", status=422)


_RATE_ERRORS: dict[str, Callable[[], AppError]] = {
    "tax_rates_country_region_jurisdiction_effective_excl": _overlap,
    "tax_rates_effective_check": _invalid_range,
}


DEADLOCK_RETRIES = 3


def _guarded[T](session: Session, op: Callable[[], T]) -> T:
    """Run `op` in a savepoint; map the tax_rates constraint violations to AppErrors.

    Two transactions inserting conflicting ranges at the same moment each see the other's
    in-progress row and wait on it, and Postgres breaks the cycle by aborting one with a
    deadlock (40P01) instead of an exclusion violation. Rolling back to the savepoint keeps
    the transaction usable, and the retry waits for the winner and then reports the overlap.
    """
    for attempt in range(DEADLOCK_RETRIES + 1):
        try:
            with session.begin_nested():
                return op()
        except IntegrityError as exc:
            diag = getattr(exc.orig, "diag", None)
            make = _RATE_ERRORS.get(getattr(diag, "constraint_name", None) or "")
            if make is None:
                raise
            raise make() from exc
        except OperationalError as exc:
            if getattr(exc.orig, "sqlstate", None) != "40P01" or attempt == DEADLOCK_RETRIES:
                raise
    raise AssertionError("unreachable")


def _postal(country: str, postal_code: str | None) -> str | None:
    return normalize_postal_code(country, postal_code) if postal_code else None


# ---------------------------------------------------------------- admin: rates


def list_rates(
    session: Session,
    *,
    country: str | None,
    region: str | None,
    jurisdiction: str | None,
    active_on: date | None,
    after: str | None,
    limit: int | None,
) -> Page[TaxRateOut]:
    n = clamp_limit(limit)
    rows = repo.list_rates(
        session,
        country=country.strip().upper() if country else None,
        region=normalize_region(region, country) if region else None,
        jurisdiction=jurisdiction.strip() if jurisdiction else None,
        active_on=active_on,
        cursor=_rate_cursor(after),
        limit=n + 1,
    )
    next_cursor = None
    if len(rows) > n:
        last = rows[n - 1]
        next_cursor = encode_cursor(last.country, last.region, last.jurisdiction, last.id)
    return Page[TaxRateOut](items=[_rate_out(r) for r in rows[:n]], next_cursor=next_cursor)


def _bad_cursor() -> AppError:
    return AppError("invalid_cursor", "The pagination cursor is invalid", field="after")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _rate_cursor(after: str | None) -> tuple[str, str, str, int] | None:
    values = decode_cursor(after)
    if values is None:
        return None
    if len(values) != 4 or not all(isinstance(v, str) for v in values[:3]) or not _is_int(values[3]):
        raise _bad_cursor()
    return (values[0], values[1], values[2], values[3])


def get_rate(session: Session, rate_id: int) -> TaxRateOut:
    row = repo.get_rate(session, rate_id)
    if row is None:
        raise NotFound("tax_rate")
    return _rate_out(row)


def create_rate(session: Session, body: TaxRateCreate, *, actor_id: int | None) -> TaxRateOut:
    row = _guarded(
        session,
        lambda: repo.insert_rate(
            session,
            country=body.country,
            region=normalize_region(body.region, body.country),
            jurisdiction=body.jurisdiction,
            postal_code=_postal(body.country, body.postal_code),
            rate_bps=body.rate_bps,
            effective_from=body.effective_from,
            effective_to=body.effective_to,
        ),
    )
    audit.record(
        session,
        action="tax_rate.created",
        entity_type="tax_rate",
        entity_id=row.id,
        actor_id=actor_id,
        after=row.audit_view(),
    )
    session.commit()
    return _rate_out(row)


_NOT_NULL_FIELDS = ("country", "region", "jurisdiction", "rate_bps", "effective_from")


def update_rate(session: Session, rate_id: int, body: TaxRateUpdate, *, actor_id: int | None) -> TaxRateOut:
    before = repo.get_rate(session, rate_id, for_update=True)
    if before is None:
        raise NotFound("tax_rate")
    given = body.model_fields_set
    for name in _NOT_NULL_FIELDS:
        if name in given and getattr(body, name) is None:
            raise AppError("invalid_request", f"{name} can't be null", field=name, status=422)

    def pick(name: str) -> Any:
        return getattr(body, name) if name in given else getattr(before, name)

    country: str = pick("country")
    effective_from: date | None = pick("effective_from")
    effective_to: date | None = pick("effective_to")
    if effective_from is not None and effective_to is not None and effective_to <= effective_from:
        raise _invalid_range()
    postal_code = _postal(country, pick("postal_code"))
    after = _guarded(
        session,
        lambda: repo.update_rate(
            session,
            rate_id,
            country=country,
            region=normalize_region(pick("region"), country),
            jurisdiction=pick("jurisdiction"),
            postal_code=postal_code,
            rate_bps=pick("rate_bps"),
            effective_from=effective_from,
            effective_to=effective_to,
        ),
    )
    if after is None:  # unreachable under the row lock; keeps the type honest
        raise NotFound("tax_rate")
    if after.audit_view() != before.audit_view():
        audit.record(
            session,
            action="tax_rate.updated",
            entity_type="tax_rate",
            entity_id=rate_id,
            actor_id=actor_id,
            before=before.audit_view(),
            after=after.audit_view(),
        )
    session.commit()
    return _rate_out(after)


def delete_rate(session: Session, rate_id: int, *, actor_id: int | None) -> None:
    """Orders keep the rate and jurisdiction they used (snapshots), so deleting a rate never
    changes history; it only stops future quotes from using it."""
    before = repo.get_rate(session, rate_id, for_update=True)
    if before is None or not repo.delete_rate(session, rate_id):
        raise NotFound("tax_rate")
    audit.record(
        session,
        action="tax_rate.deleted",
        entity_type="tax_rate",
        entity_id=rate_id,
        actor_id=actor_id,
        before=before.audit_view(),
    )
    session.commit()


# ---------------------------------------------------------------- admin: lookup cache


def list_lookups(
    session: Session, *, jurisdiction: str | None, after: str | None, limit: int | None, now: datetime
) -> Page[TaxLookupOut]:
    n = clamp_limit(limit)
    rows = repo.list_lookups(
        session, jurisdiction=jurisdiction.strip() if jurisdiction else None, cursor=_lookup_cursor(after), limit=n + 1
    )
    next_cursor = None
    if len(rows) > n:
        last = rows[n - 1]
        next_cursor = encode_cursor(last.fetched_at.isoformat(), last.id)
    return Page[TaxLookupOut](items=[_lookup_out(r, now) for r in rows[:n]], next_cursor=next_cursor)


def _lookup_cursor(after: str | None) -> tuple[datetime, int] | None:
    values = decode_cursor(after)
    if values is None:
        return None
    if len(values) != 2 or not isinstance(values[0], str) or not _is_int(values[1]):
        raise _bad_cursor()
    try:
        at = datetime.fromisoformat(values[0])
    except ValueError as exc:
        raise _bad_cursor() from exc
    if at.tzinfo is None:
        raise _bad_cursor()
    return at, values[1]


def delete_lookup(session: Session, lookup_id: int, *, actor_id: int | None) -> None:
    """Forget a cached answer; the next quote for that address looks it up again."""
    before = repo.delete_lookup(session, lookup_id)
    if before is None:
        raise NotFound("tax_lookup")
    audit.record(
        session,
        action="tax_lookup.deleted",
        entity_type="tax_lookup",
        entity_id=lookup_id,
        actor_id=actor_id,
        before=before.audit_view(),
    )
    session.commit()


# ---------------------------------------------------------------- admin: report


def report(session: Session, *, from_date: date, to_date: date) -> TaxReport:
    """Tax collected by jurisdiction by month for orders paid between the two dates (both
    inclusive), net of succeeded refunds proportionally. Days and months are in each sale's
    jurisdiction zone (the `tz` of its tax snapshot, UTC without one). See repositories/tax.py."""
    if to_date < from_date:
        raise AppError("invalid_request", "`to` must be on or after `from`", field="to", status=422)
    if (to_date - from_date).days > MAX_REPORT_DAYS:
        raise AppError("invalid_request", "The report covers at most 5 years", field="to", status=422)
    rows = repo.tax_report(
        session,
        from_date=from_date,
        to_date=to_date,
        # A local day lies within a day of its UTC day (offsets are under 15h): this coarse UTC
        # window lets the paid_at index narrow the scan before the per-zone day filter.
        from_ts=datetime.combine(from_date - timedelta(days=1), time.min, tzinfo=UTC),
        to_ts=datetime.combine(to_date + timedelta(days=2), time.min, tzinfo=UTC),
        zones=sorted(TAX_ZONES),
    )
    return TaxReport(
        from_date=from_date,
        to_date=to_date,
        rows=[TaxReportRow.model_validate(r, from_attributes=True) for r in rows],
    )
