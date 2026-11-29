import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import audit, events


def test_emit_calls_subscribers_in_order(db: Session) -> None:
    seen: list[int] = []

    @events.on("test.event")
    def first(session: Session, n: int) -> None:
        seen.append(n)

    @events.on("test.event")
    def second(session: Session, n: int) -> None:
        seen.append(n * 10)

    events.emit(db, "test.event", n=2)
    assert seen == [2, 20]


def test_audit_log_is_append_only(db: Session) -> None:
    audit.record(db, action="test.action", entity_type="thing", entity_id=1, after={"a": 1})
    row_id = db.execute(text("SELECT id FROM audit_log ORDER BY id DESC LIMIT 1")).scalar_one()
    with pytest.raises(Exception, match="append-only"), db.begin_nested():
        db.execute(text("UPDATE audit_log SET action = 'x' WHERE id = :id"), {"id": row_id})
