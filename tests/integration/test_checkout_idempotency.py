"""services/idempotency: the idempotency_keys flow on its own."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.errors import AppError
from app.services import idempotency
from app.services.idempotency import Replay, Started
from tests.factories import make_user

NOW = datetime(2026, 3, 1, 12, tzinfo=UTC)


def begin(db: Session, user: int, body: object = None, key: str = "key-abcdefgh", now: datetime = NOW) -> object:
    return idempotency.begin(
        db,
        scope=f"user:{user}",
        user_id=user,
        endpoint="POST /checkout",
        key=key,
        req_hash=idempotency.request_hash(body or {"a": 1}),
        now=now,
    )


def test_request_hash_is_canonical() -> None:
    assert idempotency.request_hash({"a": 1, "b": [1, 2]}) == idempotency.request_hash({"b": [1, 2], "a": 1})
    assert idempotency.request_hash({"a": 1}) != idempotency.request_hash({"a": 2})


def test_first_use_starts_and_completed_replays(db: Session) -> None:
    user = make_user(db)
    started = begin(db, user)
    assert isinstance(started, Started) and started.checkpoint is None
    idempotency.complete(db, started, 201, {"order_number": "SF-1"})
    db.commit()
    replay = begin(db, user)
    assert replay == Replay(201, {"order_number": "SF-1"})


def test_in_progress_conflicts(db: Session) -> None:
    user = make_user(db)
    begin(db, user)
    with pytest.raises(AppError) as exc:
        begin(db, user)
    assert exc.value.code == "request_in_progress" and exc.value.status == 409


def test_different_body_rejected(db: Session) -> None:
    user = make_user(db)
    begin(db, user, {"a": 1})
    with pytest.raises(AppError) as exc:
        begin(db, user, {"a": 2})
    assert exc.value.code == "idempotency_key_reused" and exc.value.status == 422


def test_scope_separates_users(db: Session) -> None:
    a, b = make_user(db), make_user(db)
    assert isinstance(begin(db, a), Started)
    assert isinstance(begin(db, b), Started)


def test_abandon_without_checkpoint_frees_the_key(db: Session) -> None:
    user = make_user(db)
    started = begin(db, user)
    assert isinstance(started, Started)
    idempotency.abandon(db, started)
    again = begin(db, user)
    assert isinstance(again, Started) and again.checkpoint is None


def test_abandon_after_checkpoint_resumes_once(db: Session) -> None:
    user = make_user(db)
    started = begin(db, user)
    assert isinstance(started, Started)
    idempotency.save_checkpoint(db, started, {"order_id": 42}, now=NOW)
    db.commit()
    idempotency.abandon(db, started)

    resumed = begin(db, user)
    assert isinstance(resumed, Started) and resumed.record_id == started.record_id
    assert resumed.checkpoint == {"order_id": 42}
    # The resume claimed it: a concurrent second retry sees it in progress.
    with pytest.raises(AppError) as exc:
        begin(db, user)
    assert exc.value.code == "request_in_progress"


def test_expired_key_starts_fresh(db: Session) -> None:
    user = make_user(db)
    started = begin(db, user, {"a": 1})
    assert isinstance(started, Started)
    idempotency.complete(db, started, 201, {"x": 1})
    db.commit()
    later = NOW + idempotency.TTL + timedelta(seconds=1)
    fresh = begin(db, user, {"a": 2}, now=later)
    assert isinstance(fresh, Started) and fresh.record_id != started.record_id
    count = db.execute(text("SELECT count(*) FROM idempotency_keys WHERE user_id = :u"), {"u": user}).scalar_one()
    assert count == 1


@pytest.mark.parametrize("key", [None, "", "   ", "short", "x" * 256])
def test_validate_key_rejects(key: str | None) -> None:
    with pytest.raises(AppError):
        idempotency.validate_key(key)


def test_validate_key_strips() -> None:
    assert idempotency.validate_key("  abcdefgh  ") == "abcdefgh"


# --- leases: a holder that dies without abandon --------------------------------------------


def test_live_lease_conflicts_until_it_expires(db: Session) -> None:
    user = make_user(db)
    first = begin(db, user)
    assert isinstance(first, Started)
    # The holder dies: no abandon. Within the lease the key is busy...
    with pytest.raises(AppError) as exc:
        begin(db, user, now=NOW + idempotency.LEASE - timedelta(seconds=1))
    assert exc.value.code == "request_in_progress"
    # ...after it, a retry takes over. Nothing was checkpointed, so it starts over.
    second = begin(db, user, now=NOW + idempotency.LEASE)
    assert isinstance(second, Started) and second.record_id == first.record_id
    assert second.checkpoint is None and second.lease != first.lease


def test_expired_lease_with_checkpoint_resumes(db: Session) -> None:
    user = make_user(db)
    first = begin(db, user)
    assert isinstance(first, Started)
    idempotency.save_checkpoint(db, first, {"order_id": 7}, now=NOW + timedelta(minutes=1))
    db.commit()
    # The checkpoint extended the lease: one LEASE after begin it is still held.
    with pytest.raises(AppError):
        begin(db, user, now=NOW + idempotency.LEASE)
    resumed = begin(db, user, now=NOW + timedelta(minutes=1) + idempotency.LEASE)
    assert isinstance(resumed, Started) and resumed.checkpoint == {"order_id": 7}
    # The resumer holds a fresh lease: a third retry right away conflicts.
    with pytest.raises(AppError):
        begin(db, user, now=NOW + timedelta(minutes=2) + idempotency.LEASE)


def test_a_holder_that_lost_its_lease_cannot_touch_the_row(db: Session) -> None:
    user = make_user(db)
    stale = begin(db, user)
    assert isinstance(stale, Started)
    fresh = begin(db, user, now=NOW + idempotency.LEASE)
    assert isinstance(fresh, Started)

    with pytest.raises(AppError) as exc:  # its order step must roll back
        idempotency.save_checkpoint(db, stale, {"order_id": 1}, now=NOW)
    assert exc.value.code == "request_in_progress"
    assert idempotency.complete(db, stale, 201, {"x": "stale"}) is False
    idempotency.abandon(db, stale)  # must not delete the new holder's row

    assert idempotency.complete(db, fresh, 201, {"x": "fresh"}) is True
    db.commit()
    assert begin(db, user, now=NOW + idempotency.LEASE) == Replay(201, {"x": "fresh"})


def test_row_without_lease_falls_back_to_created_at(db: Session) -> None:
    """Rows written before leases existed (no locked_until) expire LEASE after created_at."""
    user = make_user(db)
    created = datetime(2026, 3, 1, 11, tzinfo=UTC)
    db.execute(
        text(
            "INSERT INTO idempotency_keys (key, user_id, scope, endpoint, request_hash, expires_at, created_at)"
            " VALUES ('key-abcdefgh', :u, :s, 'POST /checkout', :h, :e, :c)"
        ),
        {
            "u": user,
            "s": f"user:{user}",
            "h": idempotency.request_hash({"a": 1}),
            "e": NOW + idempotency.TTL,
            "c": created,
        },
    )
    with pytest.raises(AppError):
        begin(db, user, now=created + idempotency.LEASE - timedelta(seconds=1))
    assert isinstance(begin(db, user, now=created + idempotency.LEASE), Started)
