"""Admin audit log: filters by actor, entity, action and date; keyset pagination."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import make_user
from tests.factories.ops import T0, login_admin


def add(db: Session, *, actor: int | None, action: str, etype: str, eid: int | None, minutes: int) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO audit_log (actor_id, action, entity_type, entity_id, before, after, created_at)"
                " VALUES (:a, :act, :t, :e, CAST(:b AS jsonb), CAST(:af AS jsonb), :at) RETURNING id"
            ),
            {
                "a": actor,
                "act": action,
                "t": etype,
                "e": eid,
                "b": '{"status": "pending"}',
                "af": '{"status": "paid", "items": [1, 2]}',
                "at": T0 + timedelta(minutes=minutes),
            },
        ).scalar_one()
    )


def test_filters_and_shape(client: TestClient, db: Session) -> None:
    alice = make_user(db, email="alice@audit.test", role="admin")
    bob = make_user(db, email="bob@audit.test", role="admin")
    r1 = add(db, actor=alice, action="product.update", etype="product", eid=7, minutes=0)
    r2 = add(db, actor=bob, action="order.paid", etype="order", eid=7, minutes=1)
    r3 = add(db, actor=None, action="order.paid", etype="order", eid=8, minutes=2)
    r4 = add(db, actor=alice, action="job.retry", etype="job", eid=1, minutes=3)
    login_admin(client, db)

    def ids(**params: object) -> list[int]:
        res = client.get(
            "/api/v1/admin/audit",
            params={"limit": 100, "from": T0.isoformat(), "to": (T0 + timedelta(hours=1)).isoformat(), **params},
        )
        assert res.status_code == 200, res.text
        return [e["id"] for e in res.json()["items"]]

    assert ids() == [r4, r3, r2, r1]
    assert ids(actor_id=alice) == [r4, r1]
    assert ids(entity_type="order") == [r3, r2]
    assert ids(entity_type="order", entity_id=7) == [r2]
    assert ids(action="order.paid") == [r3, r2]
    assert ids(**{"from": (T0 + timedelta(minutes=1)).isoformat()}) == [r4, r3, r2]
    assert ids(to=(T0 + timedelta(minutes=2)).isoformat()) == [r2, r1]  # exclusive

    entry = next(
        e
        for e in client.get("/api/v1/admin/audit", params={"entity_type": "order", "entity_id": 7}).json()["items"]
        if e["id"] == r2
    )
    assert entry["actor_email"] == "bob@audit.test"
    assert entry["before"] == {"status": "pending"} and entry["after"] == {"status": "paid", "items": [1, 2]}
    system = client.get("/api/v1/admin/audit", params={"entity_type": "order", "entity_id": 8}).json()["items"][0]
    assert system["actor_id"] is None and system["actor_email"] is None


def test_paginates_with_ties(client: TestClient, db: Session) -> None:
    actor = make_user(db, role="admin")
    ids = [add(db, actor=actor, action="x.tie", etype="tie", eid=1, minutes=0) for _ in range(5)]
    login_admin(client, db)
    seen: list[int] = []
    after = None
    while True:
        params: dict[str, object] = {"actor_id": actor, "limit": 2}
        if after:
            params["after"] = after
        body = client.get("/api/v1/admin/audit", params=params).json()
        seen.extend(e["id"] for e in body["items"])
        after = body["next_cursor"]
        if after is None:
            break
    assert seen == sorted(ids, reverse=True)


def test_bad_parameters(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    assert client.get("/api/v1/admin/audit", params={"after": "nope"}).status_code == 400
    assert client.get("/api/v1/admin/audit", params={"actor_id": "me"}).status_code == 422
