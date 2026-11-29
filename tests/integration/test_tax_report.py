"""Tax report SQL: by jurisdiction by month from paid order_items, net of refunds proportionally."""

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.errors import AppError
from app.schemas.tax import TaxReportRow
from app.services import tax as service
from tests.factories.tax import Line, make_order


def at(y: int, m: int, d: int, h: int = 12) -> datetime:
    return datetime(y, m, d, h, tzinfo=UTC)


def rows(db: Session, start: date, end: date) -> list[tuple[object, ...]]:
    report = service.report(db, from_date=start, to_date=end)
    return [
        (r.month, r.jurisdiction, r.order_count, r.taxable_cents, r.tax_cents, r.refunded_tax_cents, r.net_tax_cents)
        for r in report.rows
    ]


def test_groups_by_month_and_jurisdiction(db: Session) -> None:
    make_order(db, [Line(10000, tax_cents=725)], paid_at=at(2026, 1, 3))
    make_order(db, [Line(2000, tax_cents=145), Line(1000, tax_cents=95, jurisdiction="LA")], paid_at=at(2026, 1, 20))
    make_order(db, [Line(5000, quantity=2, discount_cents=1000, tax_cents=653)], paid_at=at(2026, 2, 1))
    make_order(db, [Line(4000, tax_cents=380, jurisdiction="LA")], paid_at=at(2026, 2, 28))

    assert rows(db, date(2026, 1, 1), date(2026, 2, 28)) == [
        (date(2026, 1, 1), "California", 2, 12000, 870, 0, 870),
        (date(2026, 1, 1), "LA", 1, 1000, 95, 0, 95),
        (date(2026, 2, 1), "California", 1, 9000, 653, 0, 653),  # taxable = subtotal - discount
        (date(2026, 2, 1), "LA", 1, 4000, 380, 0, 380),
    ]


def test_only_paid_orders_count(db: Session) -> None:
    make_order(db, [Line(10000, tax_cents=725)], paid_at=None)  # pending
    make_order(db, [Line(10000, tax_cents=725)], paid_at=None, status="failed")
    make_order(db, [Line(10000, tax_cents=725)], paid_at=None, status="canceled")
    make_order(db, [Line(10000, tax_cents=725)], paid_at=at(2026, 1, 10))
    assert rows(db, date(2026, 1, 1), date(2026, 1, 31)) == [(date(2026, 1, 1), "California", 1, 10000, 725, 0, 725)]


def test_lines_without_a_jurisdiction_are_left_out(db: Session) -> None:
    make_order(db, [Line(10000, jurisdiction=None, rate_bps=None), Line(1000, tax_cents=73)], paid_at=at(2026, 1, 10))
    assert rows(db, date(2026, 1, 1), date(2026, 1, 31)) == [(date(2026, 1, 1), "California", 1, 1000, 73, 0, 73)]


def test_range_bounds_are_inclusive_days_in_utc(db: Session) -> None:
    make_order(db, [Line(100, tax_cents=7)], paid_at=datetime(2026, 1, 31, 23, 59, 59, tzinfo=UTC))
    make_order(db, [Line(200, tax_cents=15)], paid_at=datetime(2026, 2, 1, 0, 0, tzinfo=UTC))
    make_order(db, [Line(300, tax_cents=22)], paid_at=datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC))
    # 2026-02-01 03:00 in UTC+5 is still January 31 in UTC.
    make_order(db, [Line(400, tax_cents=29)], paid_at=datetime(2026, 2, 1, 3, 0, tzinfo=timezone(timedelta(hours=5))))

    assert rows(db, date(2026, 1, 1), date(2026, 1, 31)) == [(date(2026, 1, 1), "California", 2, 500, 36, 0, 36)]
    assert rows(db, date(2026, 1, 31), date(2026, 2, 1)) == [
        (date(2026, 1, 1), "California", 2, 500, 36, 0, 36),
        (date(2026, 2, 1), "California", 1, 200, 15, 0, 15),
    ]


def test_full_refund_nets_to_zero(db: Session) -> None:
    make_order(
        db, [Line(10000, tax_cents=725)], paid_at=at(2026, 3, 1), status="refunded", refunds=((10725, "succeeded"),)
    )
    assert rows(db, date(2026, 3, 1), date(2026, 3, 31)) == [(date(2026, 3, 1), "California", 1, 10000, 725, 725, 0)]


def test_partial_refund_reduces_each_lines_tax_proportionally(db: Session) -> None:
    # Total 10725 + 5390 = 16115 (two jurisdictions). Refund 8057 cents (~half).
    make_order(
        db,
        [Line(10000, tax_cents=725), Line(5000, tax_cents=390, jurisdiction="LA")],
        paid_at=at(2026, 3, 1),
        status="partially_refunded",
        refunds=((5000, "succeeded"), (3057, "succeeded"), (2000, "failed"), (1000, "pending")),
    )
    # California: 725 x 8057 / 16115 = 362.48 -> 362; LA: 390 x 8057 / 16115 = 194.99 -> 195
    assert rows(db, date(2026, 3, 1), date(2026, 3, 31)) == [
        (date(2026, 3, 1), "California", 1, 10000, 725, 362, 363),
        (date(2026, 3, 1), "LA", 1, 5000, 390, 195, 195),
    ]


def test_refund_rounding_is_half_up(db: Session) -> None:
    # Tax 1, total 2 (subtotal 1 + tax 1), refund 1: 1 x 1 / 2 = 0.5 -> 1.
    make_order(db, [Line(1, tax_cents=1)], paid_at=at(2026, 3, 1), refunds=((1, "succeeded"),))
    assert rows(db, date(2026, 3, 1), date(2026, 3, 31))[0][5:] == (1, 0)


def test_refunds_count_against_the_sale_month(db: Session) -> None:
    # Paid in January, refunded later: January's net goes down; February has no row.
    make_order(db, [Line(10000, tax_cents=725)], paid_at=at(2026, 1, 31), refunds=((5363, "succeeded"),))
    assert rows(db, date(2026, 1, 1), date(2026, 2, 28)) == [(date(2026, 1, 1), "California", 1, 10000, 725, 363, 362)]


def test_refunds_over_the_total_are_capped(db: Session) -> None:
    # Can't happen through the refund service (C4), but the report never goes negative.
    order = make_order(db, [Line(10000, tax_cents=725)], paid_at=at(2026, 3, 1), refunds=((10725, "succeeded"),))
    payment = db.execute(text("SELECT id FROM payments WHERE order_id = :o"), {"o": order}).scalar_one()
    db.execute(
        text("INSERT INTO refunds (payment_id, amount_cents, status) VALUES (:p, 500, 'succeeded')"), {"p": payment}
    )
    assert rows(db, date(2026, 3, 1), date(2026, 3, 31))[0][5:] == (725, 0)


def test_large_amounts_do_not_overflow(db: Session) -> None:
    big = 900_000_000_000  # $9bn line
    tax = 65_250_000_000
    make_order(db, [Line(big, tax_cents=tax)], paid_at=at(2026, 3, 1), refunds=((big + tax, "succeeded"),))
    assert rows(db, date(2026, 3, 1), date(2026, 3, 31))[0][4:] == (tax, tax, 0)


def test_zero_total_orders_are_fine(db: Session) -> None:
    make_order(db, [Line(10000, discount_cents=10000)], paid_at=at(2026, 3, 1))
    assert rows(db, date(2026, 3, 1), date(2026, 3, 31)) == [(date(2026, 3, 1), "California", 1, 0, 0, 0, 0)]


def test_empty_report(db: Session) -> None:
    report = service.report(db, from_date=date(2026, 3, 1), to_date=date(2026, 3, 31))
    assert report.rows == [] and (report.from_date, report.to_date) == (date(2026, 3, 1), date(2026, 3, 31))


def test_report_rows_are_typed(db: Session) -> None:
    make_order(db, [Line(10000, tax_cents=725)], paid_at=at(2026, 3, 1))
    [row] = service.report(db, from_date=date(2026, 3, 1), to_date=date(2026, 3, 1)).rows
    assert isinstance(row, TaxReportRow) and row.currency == "USD"


@pytest.mark.parametrize(("start", "end"), [(date(2026, 3, 2), date(2026, 3, 1)), (date(2020, 1, 1), date(2026, 1, 1))])
def test_report_rejects_bad_ranges(db: Session, start: date, end: date) -> None:
    with pytest.raises(AppError) as err:
        service.report(db, from_date=start, to_date=end)
    assert err.value.status == 422


# ---------------------------------------------------------------- jurisdiction time zones

LA_TZ = {"tz": "America/Los_Angeles"}


def test_month_is_the_jurisdictions_local_month(db: Session) -> None:
    # 18:00 PDT on June 30 is 01:00 UTC on July 1: a California return files it under June.
    make_order(db, [Line(10000, tax_cents=725)], paid_at=datetime(2026, 7, 1, 1, tzinfo=UTC), tax_detail=LA_TZ)
    # 00:30 PDT on July 1.
    make_order(db, [Line(10000, tax_cents=750)], paid_at=datetime(2026, 7, 1, 7, 30, tzinfo=UTC), tax_detail=LA_TZ)
    assert rows(db, date(2026, 6, 1), date(2026, 7, 31)) == [
        (date(2026, 6, 1), "California", 1, 10000, 725, 0, 725),
        (date(2026, 7, 1), "California", 1, 10000, 750, 0, 750),
    ]


def test_range_bounds_are_local_days_in_the_jurisdiction_zone(db: Session) -> None:
    make_order(db, [Line(10000, tax_cents=725)], paid_at=datetime(2026, 7, 1, 1, tzinfo=UTC), tax_detail=LA_TZ)
    # Local June 30: in a June report, not in a July one, though its UTC day is July 1.
    assert rows(db, date(2026, 6, 30), date(2026, 6, 30)) == [(date(2026, 6, 1), "California", 1, 10000, 725, 0, 725)]
    assert rows(db, date(2026, 7, 1), date(2026, 7, 31)) == []
    # And a sale on local July 31 late evening (UTC Aug 1) is in the July report.
    make_order(db, [Line(100, tax_cents=7)], paid_at=datetime(2026, 8, 1, 6, tzinfo=UTC), tax_detail=LA_TZ)
    assert rows(db, date(2026, 7, 1), date(2026, 7, 31)) == [(date(2026, 7, 1), "California", 1, 100, 7, 0, 7)]


@pytest.mark.parametrize("detail", [None, {}, {"tz": "Mars/Olympus_Mons"}, {"tz": "'; DROP TABLE orders; --"}])
def test_orders_without_a_known_zone_use_utc(db: Session, detail: dict[str, str] | None) -> None:
    make_order(db, [Line(10000, tax_cents=725)], paid_at=datetime(2026, 7, 1, 1, tzinfo=UTC), tax_detail=detail)
    assert rows(db, date(2026, 6, 1), date(2026, 7, 31)) == [(date(2026, 7, 1), "California", 1, 10000, 725, 0, 725)]
