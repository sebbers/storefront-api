"""Two identical usage events at the same moment, each in its own connection and transaction
(threading.Barrier): UNIQUE (user_id, idempotency_key) stores one; the other request answers
with the stored event as a duplicate. With different payloads, the loser gets 409."""

import threading
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from app.db import new_session
from app.errors import AppError
from app.services import usage as service
from app.services.usage import EventInput
from tests.factories import make_user
from tests.factories.usage import make_meter

ROUNDS = 15


def setup() -> int:
    with new_session() as s:
        make_meter(s, key="api.calls")
        user_id = make_user(s)
        s.commit()
    return user_id


def race(user_id: int, items: list[EventInput]) -> list[Any]:
    start = threading.Barrier(len(items), timeout=30)
    results: list[Any] = []
    lock = threading.Lock()

    def request(item: EventInput) -> None:
        with new_session() as s:
            start.wait()
            try:
                event, created = service.ingest_one(s, user_id, item, now=datetime.now(UTC))
                outcome: Any = ("created" if created else "duplicate", event.id)
            except AppError as exc:
                outcome = ("error", exc.code)
            with lock:
                results.append(outcome)

    threads = [threading.Thread(target=request, args=(item,)) for item in items]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return sorted(results)


def stored(user_id: int, key: str) -> int:
    with new_session() as s:
        return int(
            s.execute(
                text("SELECT count(*) FROM usage_events WHERE user_id = :u AND idempotency_key = :k"),
                {"u": user_id, "k": key},
            ).scalar_one()
        )


def test_two_concurrent_identical_events_are_stored_once(committed_db: None) -> None:
    user_id = setup()
    at = datetime.now(UTC).replace(microsecond=0)
    for n in range(ROUNDS):
        key = f"race-key-{n:04d}"
        item = EventInput("api.calls", 7, at, key)
        results = race(user_id, [item, item])
        assert [r[0] for r in results] == ["created", "duplicate"], results
        assert results[0][1] == results[1][1]  # both answers are the same stored event
        assert stored(user_id, key) == 1


def test_two_concurrent_conflicting_events_store_one_and_reject_the_other(committed_db: None) -> None:
    user_id = setup()
    at = datetime.now(UTC).replace(microsecond=0)
    for n in range(ROUNDS):
        key = f"race-key-{n:04d}"
        results = race(user_id, [EventInput("api.calls", 1, at, key), EventInput("api.calls", 2, at, key)])
        assert [r[0] for r in results] == ["created", "error"], results
        assert results[1][1] == "idempotency_key_conflict"
        assert stored(user_id, key) == 1
