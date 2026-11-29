from fastapi import APIRouter
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.deps import Admin, User
from tests.factories import login, make_user


def mount_probe(client: TestClient) -> None:
    router = APIRouter()

    @router.get("/probe/me")
    def me(user: User) -> dict[str, str]:
        return {"email": user.email}

    @router.post("/probe/admin")
    def admin(user: Admin) -> dict[str, str]:
        return {"ok": "yes"}

    client.app.include_router(router, prefix="/api/v1")  # type: ignore[attr-defined]


def test_requires_login(client: TestClient) -> None:
    mount_probe(client)
    res = client.get("/api/v1/probe/me")
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "unauthorized"


def test_session_cookie_authenticates(client: TestClient, db: Session) -> None:
    mount_probe(client)
    login(client, db, make_user(db, email="me@example.com"))
    assert client.get("/api/v1/probe/me").json() == {"email": "me@example.com"}


def test_admin_required(client: TestClient, db: Session) -> None:
    mount_probe(client)
    login(client, db, make_user(db))
    assert client.post("/api/v1/probe/admin").status_code == 403
    login(client, db, make_user(db, role="admin"))
    assert client.post("/api/v1/probe/admin").status_code == 200


def test_mutations_need_csrf_header(client: TestClient, db: Session) -> None:
    mount_probe(client)
    login(client, db, make_user(db, role="admin"))
    res = client.post("/api/v1/probe/admin", headers={"X-Requested-With": ""})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "csrf_header_missing"
