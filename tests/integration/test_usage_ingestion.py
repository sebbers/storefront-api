"""services/usage: idempotent ingestion, the ingestion window, batches, the monthly estimate."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.errors import AppError
from app.services import usage as service
from app.services.usage import EventInput
from tests.factories import make_user
from tests.factories.usage import STANDARD_TIERS, add_event, make_meter

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


def ev(key: str, qty: int = 5, meter: str = "api.calls", at: datetime | None = None) -> EventInput:
    return EventInput(meter, qty, at, key)


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db)


@pytest.fixture
def meter(db: Session) -> int:
    return make_meter(db, key="api.calls", tiers=STANDARD_TIERS)


def count_events(db: Session, user_id: int) -> int:
    return int(db.execute(text("SELECT count(*) FROM usage_events WHERE user_id = :u"), {"u": user_id}).scalar_one())


def test_new_event_is_created_with_now_as_default_time(db: Session, user: int, meter: int) -> None:
    event, created = service.ingest_one(db, user, ev("key-00001"), now=NOW)
    assert created
    assert (event.meter_id, event.quantity, event.occurred_at, event.invoice_id) == (meter, 5, NOW, None)


def test_same_event_twice_is_stored_once(db: Session, user: int, meter: int) -> None:
    at = NOW - timedelta(hours=1)
    first, created1 = service.ingest_one(db, user, ev("key-00001", at=at), now=NOW)
    again, created2 = service.ingest_one(db, user, ev("key-00001", at=at), now=NOW + timedelta(seconds=3))
    assert (created1, created2) == (True, False)
    assert again.id == first.id
    assert count_events(db, user) == 1


def test_retry_without_occurred_at_matches_the_stored_event(db: Session, user: int, meter: int) -> None:
    """A client that lets the server pick the time can retry later: 'now' differs, but the
    event is the same."""
    first, _ = service.ingest_one(db, user, ev("key-00001"), now=NOW)
    again, created = service.ingest_one(db, user, ev("key-00001"), now=NOW + timedelta(minutes=2))
    assert not created
    assert again.occurred_at == first.occurred_at == NOW


@pytest.mark.parametrize(
    "different",
    [
        ev("key-00001", qty=6),
        ev("key-00001", at=NOW - timedelta(minutes=30)),
        ev("key-00001", meter="storage.gb"),
    ],
)
def test_same_key_different_payload_conflicts(db: Session, user: int, meter: int, different: EventInput) -> None:
    make_meter(db, key="storage.gb")
    service.ingest_one(db, user, ev("key-00001", at=NOW - timedelta(hours=1)), now=NOW)
    with pytest.raises(AppError) as exc:
        service.ingest_one(db, user, different, now=NOW)
    assert (exc.value.code, exc.value.status) == ("idempotency_key_conflict", 409)
    assert count_events(db, user) == 1


def test_keys_are_scoped_per_user(db: Session, user: int, meter: int) -> None:
    other = make_user(db)
    _, created1 = service.ingest_one(db, user, ev("key-00001"), now=NOW)
    _, created2 = service.ingest_one(db, other, ev("key-00001", qty=99), now=NOW)
    assert created1 and created2


def test_unknown_meter_is_not_found(db: Session, user: int) -> None:
    with pytest.raises(AppError) as exc:
        service.ingest_one(db, user, ev("key-00001", meter="nope"), now=NOW)
    assert (exc.value.code, exc.value.status) == ("meter_not_found", 404)


def test_inactive_meter_is_not_found(db: Session, user: int) -> None:
    make_meter(db, key="old.meter", active=False)
    with pytest.raises(AppError) as exc:
        service.ingest_one(db, user, ev("key-00001", meter="old.meter"), now=NOW)
    assert exc.value.code == "meter_not_found"


def test_retry_of_an_accepted_event_survives_meter_deactivation(db: Session, user: int, meter: int) -> None:
    first, _ = service.ingest_one(db, user, ev("key-00001"), now=NOW)
    db.execute(text("UPDATE meters SET active = false WHERE id = :m"), {"m": meter})
    again, created = service.ingest_one(db, user, ev("key-00001"), now=NOW)
    assert (again.id, created) == (first.id, False)


@pytest.mark.parametrize(
    ("offset", "ok"),
    [
        (timedelta(minutes=5), True),  # at the future tolerance
        (timedelta(minutes=5, seconds=1), False),
        (-timedelta(days=35), True),  # at the oldest allowed
        (-timedelta(days=35, seconds=1), False),
    ],
)
def test_ingestion_window(db: Session, user: int, meter: int, offset: timedelta, ok: bool) -> None:
    item = ev("key-00001", at=NOW + offset)
    if ok:
        assert service.ingest_one(db, user, item, now=NOW)[1]
    else:
        with pytest.raises(AppError) as exc:
            service.ingest_one(db, user, item, now=NOW)
        expected = "occurred_at_in_future" if offset > timedelta(0) else "occurred_at_too_old"
        assert (exc.value.code, exc.value.status, exc.value.field) == (expected, 422, "occurred_at")


def test_batch_reports_each_event(db: Session, user: int, meter: int) -> None:
    service.ingest_one(db, user, ev("existing-1", qty=1), now=NOW)
    results = service.ingest(
        db,
        user,
        [
            ev("new-key-1"),
            ev("existing-1", qty=1),  # duplicate of a stored event
            ev("existing-1", qty=2),  # conflict with it
            ev("new-key-2", meter="nope"),  # unknown meter
            ev("new-key-3", at=NOW + timedelta(hours=1)),  # in the future
            ev("new-key-4", qty=7),
        ],
        now=NOW,
    )
    assert [(r.index, r.status) for r in results] == [
        (0, "created"),
        (1, "duplicate"),
        (2, "rejected"),
        (3, "rejected"),
        (4, "rejected"),
        (5, "created"),
    ]
    assert [r.error.code for r in results if r.error] == [
        "idempotency_key_conflict",
        "meter_not_found",
        "occurred_at_in_future",
    ]
    assert count_events(db, user) == 3


def test_key_repeated_inside_a_batch(db: Session, user: int, meter: int) -> None:
    results = service.ingest(db, user, [ev("dup-key-1"), ev("dup-key-1"), ev("dup-key-1", qty=9)], now=NOW)
    assert [r.status for r in results] == ["created", "duplicate", "rejected"]
    assert results[0].event is not None and results[1].event is not None
    assert results[0].event.id == results[1].event.id
    assert count_events(db, user) == 1


def test_batch_repeat_after_an_invalid_first_occurrence(db: Session, user: int, meter: int) -> None:
    results = service.ingest(db, user, [ev("dup-key-1", meter="nope"), ev("dup-key-1")], now=NOW)
    assert [r.status for r in results] == ["rejected", "created"]


def test_batch_replayed_whole_is_all_duplicates(db: Session, user: int, meter: int) -> None:
    batch = [ev(f"batch-key-{i}", qty=i) for i in range(50)]
    first = service.ingest(db, user, batch, now=NOW)
    again = service.ingest(db, user, batch, now=NOW)
    assert {r.status for r in first} == {"created"}
    assert {r.status for r in again} == {"duplicate"}
    assert [r.event.id for r in first if r.event] == [r.event.id for r in again if r.event]


# ---------------------------------------------------------------- estimate


def test_current_usage_prices_this_month_with_the_tiers(db: Session, user: int, meter: int) -> None:
    add_event(db, user, meter, 1500, datetime(2026, 11, 1, tzinfo=UTC))  # first instant of the month
    add_event(db, user, meter, 500, datetime(2026, 11, 14, tzinfo=UTC))
    add_event(db, user, meter, 9999, datetime(2026, 12, 1, tzinfo=UTC))  # next month: not counted
    est = service.current_usage(db, user, now=NOW)
    assert est.period.label() == "2026-11"
    (m,) = [m for m in est.meters if m.meter.id == meter]
    assert (m.charge.quantity, m.charge.events) == (2000, 2)
    assert m.charge.amount_cents == 1000 * 2
    assert [month.period.label() for month in m.charge.months] == ["2026-11"]
    assert est.estimated_cents == 2000


def test_current_usage_lists_unused_active_meters_at_zero(db: Session, user: int, meter: int) -> None:
    make_meter(db, key="unused.meter")
    make_meter(db, key="inactive.meter", active=False)
    est = service.current_usage(db, user, now=NOW)
    keys = {m.meter.key: m for m in est.meters}
    assert "inactive.meter" not in keys
    unused = keys["unused.meter"].charge
    assert (unused.quantity, unused.amount_cents, unused.months) == (0, 0, ())


def test_current_usage_includes_unbilled_late_events_but_not_billed_ones(db: Session, user: int, meter: int) -> None:
    add_event(db, user, meter, 2000, datetime(2026, 10, 30, tzinfo=UTC))  # late, unbilled: next invoice
    billed = add_event(db, user, meter, 50_000, datetime(2026, 10, 2, tzinfo=UTC))
    inv = db.execute(
        text(
            "INSERT INTO invoices (user_id, period_start, period_end, status) VALUES (:u, :s, :e, 'paid') RETURNING id"
        ),
        {"u": user, "s": datetime(2026, 10, 1, tzinfo=UTC), "e": datetime(2026, 11, 1, tzinfo=UTC)},
    ).scalar_one()
    db.execute(text("UPDATE usage_events SET invoice_id = :i WHERE id = :e"), {"i": inv, "e": billed})
    est = service.current_usage(db, user, now=NOW)
    (m,) = [m for m in est.meters if m.meter.id == meter]
    assert m.charge.quantity == 2000


def test_current_usage_max_aggregation(db: Session, user: int) -> None:
    seats = make_meter(db, key="seats.peak", aggregation="max", unit="seat", tiers=[{"up_to": None, "unit_cents": 500}])
    for q in (3, 8, 5):
        add_event(db, user, seats, q, NOW - timedelta(days=1))
    (m,) = [m for m in service.current_usage(db, user, now=NOW).meters if m.meter.id == seats]
    assert (m.charge.quantity, m.charge.amount_cents) == (8, 4000)
