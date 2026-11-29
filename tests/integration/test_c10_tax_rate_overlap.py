"""C10: overlapping tax rate ranges for one jurisdiction are rejected, by the database itself
(exclusion constraint) and by the service as a clean 409. Adjacent [a,b) then [b,c) is fine."""

from datetime import date

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.errors import Conflict
from app.repositories import tax as repo
from app.schemas.tax import TaxRateCreate, TaxRateUpdate
from app.services import tax as service
from tests.factories.tax import make_rate


def insert_raw(db: Session, jurisdiction: str, start: str, end: str | None, *, region: str = "CA") -> None:
    db.execute(
        text(
            "INSERT INTO tax_rates (country, region, jurisdiction, rate_bps, effective)"
            " VALUES ('US', :r, :j, 725, daterange(CAST(:s AS date), CAST(:e AS date), '[)'))"
        ),
        {"r": region, "j": jurisdiction, "s": start, "e": end},
    )


def violates(db: Session, jurisdiction: str, start: str, end: str | None, *, region: str = "CA") -> str | None:
    """The constraint a raw insert violates, or None if it succeeds."""
    try:
        with db.begin_nested():
            insert_raw(db, jurisdiction, start, end, region=region)
    except IntegrityError as exc:
        return str(exc.orig.diag.constraint_name)  # type: ignore[union-attr]
    return None


EXCL = "tax_rates_country_region_jurisdiction_effective_excl"


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-03-01", "2026-04-01"),  # inside
        ("2025-12-01", "2026-01-02"),  # overlaps the start by one day
        ("2026-06-30", "2026-09-01"),  # overlaps the end by one day
        ("2025-01-01", None),  # open-ended, covers everything
        ("2026-01-01", "2026-07-01"),  # identical
    ],
)
def test_c10_database_rejects_overlapping_ranges(db: Session, start: str, end: str | None) -> None:
    insert_raw(db, "California", "2026-01-01", "2026-07-01")
    assert violates(db, "California", start, end) == EXCL


def test_c10_database_rejects_overlap_with_an_open_ended_rate(db: Session) -> None:
    insert_raw(db, "California", "2026-01-01", None)
    assert violates(db, "California", "2030-01-01", "2030-02-01") == EXCL


def test_c10_database_allows_adjacent_ranges(db: Session) -> None:
    insert_raw(db, "California", "2026-01-01", "2026-07-01")
    assert violates(db, "California", "2026-07-01", "2027-01-01") is None  # [b, c) after [a, b)
    assert violates(db, "California", "2025-07-01", "2026-01-01") is None  # [z, a) before [a, b)
    assert violates(db, "California", "2027-01-01", None) is None


def test_c10_other_jurisdictions_and_regions_may_overlap(db: Session) -> None:
    insert_raw(db, "California", "2026-01-01", None)
    assert violates(db, "San Francisco", "2026-01-01", None) is None
    assert violates(db, "California", "2026-01-01", None, region="NV") is None


def test_c10_database_rejects_empty_ranges(db: Session) -> None:
    assert violates(db, "California", "2026-01-01", "2026-01-01") == "tax_rates_effective_check"


def body(start: date, end: date | None, jurisdiction: str = "California", rate: int = 725) -> TaxRateCreate:
    return TaxRateCreate(region="CA", jurisdiction=jurisdiction, rate_bps=rate, effective_from=start, effective_to=end)


def test_c10_service_maps_overlap_to_409(db: Session) -> None:
    service.create_rate(db, body(date(2026, 1, 1), date(2026, 7, 1)), actor_id=None)
    with pytest.raises(Conflict) as err:
        service.create_rate(db, body(date(2026, 6, 1), None), actor_id=None)
    assert err.value.code == "tax_rate_overlap" and err.value.status == 409
    # The savepoint kept the transaction usable, and nothing was inserted.
    assert db.execute(text("SELECT count(*) FROM tax_rates")).scalar_one() == 1


def test_c10_service_allows_adjacent_ranges(db: Session) -> None:
    first = service.create_rate(db, body(date(2026, 1, 1), date(2026, 7, 1)), actor_id=None)
    second = service.create_rate(db, body(date(2026, 7, 1), None, rate=750), actor_id=None)
    assert (first.effective_to, second.effective_from, second.effective_to) == (
        date(2026, 7, 1),
        date(2026, 7, 1),
        None,
    )


def test_c10_update_that_would_overlap_is_409(db: Session) -> None:
    first = make_rate(db, jurisdiction="California", start=date(2026, 1, 1), end=date(2026, 7, 1))
    make_rate(db, jurisdiction="California", start=date(2026, 7, 1), end=None)
    with pytest.raises(Conflict) as err:
        service.update_rate(db, first, TaxRateUpdate(effective_to=date(2026, 8, 1)), actor_id=None)
    assert err.value.code == "tax_rate_overlap"
    # Shortening is fine, and extending back up to the boundary is fine.
    service.update_rate(db, first, TaxRateUpdate(effective_to=date(2026, 6, 1)), actor_id=None)
    out = service.update_rate(db, first, TaxRateUpdate(effective_to=date(2026, 7, 1)), actor_id=None)
    assert out.effective_to == date(2026, 7, 1)


def test_c10_renaming_into_an_overlapping_jurisdiction_is_409(db: Session) -> None:
    make_rate(db, jurisdiction="California", start=date(2026, 1, 1))
    other = make_rate(db, jurisdiction="Calif.", start=date(2026, 1, 1))
    with pytest.raises(Conflict):
        service.update_rate(db, other, TaxRateUpdate(jurisdiction="California"), actor_id=None)


def test_c10_a_deadlock_between_conflicting_inserts_is_retried(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    # Concurrent conflicting inserts can end in 40P01 instead of an exclusion violation (see the
    # concurrency test). The service retries inside its savepoint and reports the real outcome.
    real_insert = repo.insert_rate
    calls: list[int] = []

    def flaky(*args: object, **kwargs: object) -> repo.TaxRateRow:
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("INSERT", {}, psycopg.errors.DeadlockDetected("deadlock detected"))
        return real_insert(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(repo, "insert_rate", flaky)
    out = service.create_rate(db, body(date(2026, 1, 1), None), actor_id=None)
    assert out.rate_bps == 725 and len(calls) == 2


def test_c10_persistent_deadlocks_are_not_swallowed(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def always(*args: object, **kwargs: object) -> repo.TaxRateRow:
        raise OperationalError("INSERT", {}, psycopg.errors.DeadlockDetected("deadlock detected"))

    monkeypatch.setattr(repo, "insert_rate", always)
    with pytest.raises(OperationalError):
        service.create_rate(db, body(date(2026, 1, 1), None), actor_id=None)
