"""Tax test helpers: rates, cache rows, a stub rate service, paid orders for the report."""

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import count
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.repositories import tax as tax_repo
from app.schemas.common import Address
from app.services import tax_lookup
from app.services.tax_lookup import ServiceAnswer, TaxServiceError, hash_for
from tests.factories import make_product, make_user

_seq = count(1)

SF = Address(line1="1 Market St", city="San Francisco", region="CA", postal_code="94102", country="US")
LA = Address(line1="200 N Spring St", city="Los Angeles", region="CA", postal_code="90012", country="US")
FRESNO = Address(line1="2600 Fresno St", city="Fresno", region="CA", postal_code="93721", country="US")
OREGON = Address(line1="1 Pioneer Sq", city="Portland", region="OR", postal_code="97204", country="US")


def make_rate(
    db: Session,
    *,
    jurisdiction: str = "California",
    rate_bps: int = 725,
    region: str = "CA",
    country: str = "US",
    postal_code: str | None = None,
    start: date | None = date(2020, 1, 1),
    end: date | None = None,
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO tax_rates (country, region, jurisdiction, postal_code, rate_bps, effective)"
                " VALUES (:c, :r, :j, :p, :bps, daterange(CAST(:s AS date), CAST(:e AS date), '[)')) RETURNING id"
            ),
            {"c": country, "r": region, "j": jurisdiction, "p": postal_code, "bps": rate_bps, "s": start, "e": end},
        ).scalar_one()
    )


def make_lookup(
    db: Session,
    address: Address,
    *,
    jurisdiction: str = "Cached District",
    rate_bps: int = 900,
    source: str = "service",
    fetched_at: datetime,
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO tax_lookups (address_hash, jurisdiction, rate_bps, source, fetched_at)"
                " VALUES (:h, :j, :r, :s, :f) RETURNING id"
            ),
            {"h": hash_for(address), "j": jurisdiction, "r": rate_bps, "s": source, "f": fetched_at},
        ).scalar_one()
    )


def cache_into(db: Session, monkeypatch: Any) -> None:
    """Point tax_lookup's own-transaction cache write at the test's rolled-back session, so
    tests using `db` leave nothing committed behind (and can see the row they wrote)."""

    def store(**row: Any) -> None:
        tax_repo.upsert_lookup(db, **row)

    monkeypatch.setattr(tax_lookup, "store_lookup", store)


def lookup_count(db: Session) -> int:
    return int(db.execute(text("SELECT count(*) FROM tax_lookups")).scalar_one())


@dataclass
class StubService:
    """A TaxService that answers from memory (or raises), counting calls. Never touches the network."""

    answer: ServiceAnswer | None = None
    error: Exception | None = None
    calls: list[Address] = field(default_factory=list)

    def lookup(self, address: Address) -> ServiceAnswer:
        self.calls.append(address)
        if self.error is not None:
            raise self.error
        if self.answer is None:
            raise TaxServiceError("no answer configured")
        return self.answer


@dataclass(frozen=True)
class Line:
    unit_amount_cents: int
    quantity: int = 1
    discount_cents: int = 0
    tax_cents: int = 0
    jurisdiction: str | None = "California"
    rate_bps: int | None = 725


def make_order(
    db: Session,
    lines: list[Line],
    *,
    paid_at: datetime | None,
    status: str | None = None,
    refunds: tuple[tuple[int, str], ...] = (),
    user_id: int | None = None,
    tax_detail: dict[str, Any] | None = None,
) -> int:
    """An order with item snapshots, a succeeded payment if paid, and refunds (amount, status)."""
    uid = user_id or make_user(db)
    product_id, price_id = make_product(db)
    subtotal = sum(li.unit_amount_cents * li.quantity for li in lines)
    discount = sum(li.discount_cents for li in lines)
    tax = sum(li.tax_cents for li in lines)
    total = subtotal - discount + tax
    order_status = status or ("paid" if paid_at is not None else "pending")
    order_id = int(
        db.execute(
            text(
                "INSERT INTO orders (user_id, kind, status, subtotal_cents, discount_cents, tax_cents, total_cents,"
                " paid_at, tax_detail) VALUES (:u, 'checkout', :st, :sub, :disc, :tax, :tot, :paid,"
                " CAST(:detail AS jsonb)) RETURNING id"
            ),
            {
                "u": uid,
                "st": order_status,
                "sub": subtotal,
                "disc": discount,
                "tax": tax,
                "tot": total,
                "paid": paid_at,
                "detail": json.dumps(tax_detail) if tax_detail is not None else None,
            },
        ).scalar_one()
    )
    for li in lines:
        db.execute(
            text(
                "INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind, unit_amount_cents,"
                " quantity, discount_cents, tax_cents, tax_rate_bps, tax_jurisdiction, line_total_cents)"
                " VALUES (:o, :p, :pr, 'Thing', 'one_time', :unit, :q, :d, :t, :rate, :j, :lt)"
            ),
            {
                "o": order_id,
                "p": product_id,
                "pr": price_id,
                "unit": li.unit_amount_cents,
                "q": li.quantity,
                "d": li.discount_cents,
                "t": li.tax_cents,
                "rate": li.rate_bps,
                "j": li.jurisdiction,
                "lt": li.unit_amount_cents * li.quantity - li.discount_cents + li.tax_cents,
            },
        )
    if paid_at is not None and total > 0:
        payment_id = db.execute(
            text(
                "INSERT INTO payments (order_id, provider, provider_payment_id, amount_cents, status)"
                " VALUES (:o, 'fake', :pid, :amt, 'succeeded') RETURNING id"
            ),
            {"o": order_id, "pid": f"pi_tax_{next(_seq)}_{order_id}", "amt": total},
        ).scalar_one()
        for amount, refund_status in refunds:
            db.execute(
                text("INSERT INTO refunds (payment_id, amount_cents, status) VALUES (:p, :a, :s)"),
                {"p": payment_id, "a": amount, "s": refund_status},
            )
    return order_id
