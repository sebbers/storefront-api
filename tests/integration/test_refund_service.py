"""services/refunds: the two-transaction admin flow, order transitions, key revocation,
events, emails, provider failures and idempotent retries."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events
from app.auth.sessions import CurrentUser
from app.errors import AppError
from app.payments.fake import FakeProvider
from app.payments.provider import ProviderError, RefundResult
from app.services import refunds
from tests.factories import make_user
from tests.factories.commerce import emails, make_fake, paid_order, provider_override, refund_row

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


@pytest.fixture
def admin(db: Session) -> CurrentUser:
    uid = make_user(db, role="admin", email="admin@example.com", name="Ada Admin")
    return CurrentUser(uid, "admin@example.com", "Ada Admin", "admin", True, 0)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    for name in ("refund.succeeded", "order.refunded"):
        current = list(events._subscribers[name])
        monkeypatch.setitem(
            events._subscribers, name, [*current, lambda session, _n=name, **data: seen.append((_n, data))]
        )
    return seen


def refund(
    db: Session,
    fake: FakeProvider,
    admin: CurrentUser,
    order_id: int,
    amount: int,
    *,
    key: str | None = None,
    reason: str = "Customer asked",
) -> refunds.RefundRequestResult:
    return refunds.create_refund(
        db,
        fake,
        admin,
        order_id=order_id,
        amount_cents=amount,
        reason=reason,
        idempotency_key=key or f"refund-key-{order_id}-{amount}-{len(fake.calls)}",
        now=NOW,
    )


def order_status(db: Session, order_id: int) -> str:
    return str(db.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one())


def test_partial_refund(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000, license=True, keys=1)

    result = refund(db, fake, admin, order.id, 2000)

    assert result.status_code == 201 and not result.replayed
    body = result.body
    assert (body["amount_cents"], body["status"], body["currency"], body["order_id"]) == (
        2000,
        "succeeded",
        "USD",
        order.id,
    )
    row = refund_row(db, body["id"])
    assert (
        row.provider_refund_id.startswith("re_fake_") and row.created_by == admin.id and row.reason == "Customer asked"
    )
    assert order_status(db, order.id) == "partially_refunded"
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE revoked_at IS NOT NULL")).scalar_one() == 0
    (_, call) = next(c for c in fake.calls if c[0] == "refund")
    assert call["idempotency_key"] == f"refund:{body['id']}" and call["amount_cents"] == 2000
    assert call["metadata"] == {"refund_id": str(body["id"])}  # so an early webhook finds the row
    assert emitted == [
        (
            "refund.succeeded",
            {"refund_id": body["id"], "payment_id": row.payment_id, "order_id": order.id, "amount_cents": 2000},
        ),
        ("order.refunded", {"order_id": order.id, "fully": False}),
    ]
    (mail,) = emails(db, "refund")
    assert mail.dedupe_key == f"email:refund:{body['id']}"
    assert mail.payload["context"]["amount_cents"] == 2000 and mail.payload["context"]["fully"] is False
    actions = db.execute(
        text("SELECT action, actor_id FROM audit_log WHERE entity_type IN ('refund', 'order') ORDER BY id")
    ).all()
    assert [a for a in actions if a.action.startswith(("refund.", "order.partially"))] == [
        ("refund.requested", admin.id),
        ("refund.succeeded", admin.id),
        ("order.partially_refunded", admin.id),
    ]


def test_full_refund_in_two_steps_revokes_keys(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    order = paid_order(shop, db, fake, amount_cents=2500, quantity=2, license=True, keys=2)

    refund(db, fake, admin, order.id, 1000)
    refund(db, fake, admin, order.id, 4000)

    assert order_status(db, order.id) == "refunded"
    keys = db.execute(text("SELECT order_item_id, revoked_at FROM license_keys")).all()
    assert len(keys) == 2 and all(k.order_item_id is not None and k.revoked_at == NOW for k in keys)
    assert emitted[-1] == ("order.refunded", {"order_id": order.id, "fully": True})
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'license_keys.revoked'")).scalar_one() == 1
    assert emails(db, "refund")[-1].payload["context"]["fully"] is True
    # The customer no longer sees the keys.
    detail = shop.get(f"/api/v1/account/orders/{order.number}").json()
    assert detail["status"] == "refunded" and detail["items"][0]["license_keys"] == []


def test_refund_exceeding_what_is_left_is_rejected(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    refund(db, fake, admin, order.id, 3000)

    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order.id, 2001)
    assert (exc.value.code, exc.value.status, exc.value.field) == ("refund_exceeds_remaining", 422, "amount_cents")
    assert "2000" in exc.value.message
    assert db.execute(text("SELECT count(*) FROM refunds")).scalar_one() == 1
    # The rejected key is free again (nothing was committed for it).
    assert (
        db.execute(text("SELECT count(*) FROM idempotency_keys WHERE endpoint LIKE 'POST /admin%'")).scalar_one() == 1
    )


def test_fully_refunded_order_has_nothing_left(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    refund(db, fake, admin, order.id, 5000)
    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order.id, 1)
    assert exc.value.code == "refund_exceeds_remaining"


def test_same_key_replays_and_never_refunds_twice(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    first = refund(db, fake, admin, order.id, 1500, key="refund-same-key")
    again = refund(db, fake, admin, order.id, 1500, key="refund-same-key")
    assert again.replayed and again.body == first.body
    assert db.execute(text("SELECT count(*) FROM refunds")).scalar_one() == 1 and fake.count("refund") == 1

    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order.id, 1600, key="refund-same-key")
    assert exc.value.code == "idempotency_key_reused"


def test_keys_are_scoped_per_admin(shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    other_id = make_user(db, role="admin")
    other = CurrentUser(other_id, "o@example.com", "Other", "admin", True, 0)
    refund(db, fake, admin, order.id, 1000, key="refund-shared-key")
    refund(db, fake, other, order.id, 1000, key="refund-shared-key")
    assert db.execute(text("SELECT count(*) FROM refunds")).scalar_one() == 2


def test_transient_provider_error_keeps_it_pending_and_a_retry_finishes(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    fake.fail_next = ProviderError("APIConnectionError", "Network down")

    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order.id, 2000, key="refund-retry-key")
    assert (exc.value.code, exc.value.status) == ("payment_provider_error", 502)
    (row,) = db.execute(text("SELECT * FROM refunds")).all()
    assert row.status == "pending" and row.provider_refund_id is None
    # Pending counts against what is left.
    with pytest.raises(AppError):
        refund(db, fake, admin, order.id, 3001)

    result = refund(db, fake, admin, order.id, 2000, key="refund-retry-key")
    assert result.body["id"] == row.id and result.body["status"] == "succeeded"
    assert db.execute(text("SELECT count(*) FROM refunds")).scalar_one() == 1
    assert order_status(db, order.id) == "partially_refunded"


def test_provider_refusal_fails_the_refund_and_frees_the_amount(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    fake.fail_next = ProviderError("charge_disputed", "The charge is disputed")

    for _ in range(2):  # the retry with the same key gets the same answer
        with pytest.raises(AppError) as exc:
            refund(db, fake, admin, order.id, 5000, key="refund-refused-key")
        assert (exc.value.code, exc.value.status) == ("refund_failed", 502)
    (row,) = db.execute(text("SELECT * FROM refunds")).all()
    assert row.status == "failed" and "charge_disputed" in row.failure_message
    assert order_status(db, order.id) == "paid"
    assert emails(db, "refund") == []

    assert refund(db, fake, admin, order.id, 5000).body["status"] == "succeeded"
    assert order_status(db, order.id) == "refunded"


def test_provider_pending_result_waits_for_the_webhook(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    monkeypatch.setattr(fake, "refund", lambda **kw: RefundResult("re_async_1", "pending"))

    result = refund(db, fake, admin, order.id, 5000)

    assert result.body["status"] == "pending" and result.body["provider_refund_id"] == "re_async_1"
    assert order_status(db, order.id) == "paid" and emails(db, "refund") == []
    listing = refunds.list_refunds(db, order.id)
    assert (listing.refunded_cents, listing.pending_cents, listing.remaining_cents) == (0, 5000, 0)


def test_unpaid_orders_cannot_be_refunded(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    from tests.factories import login, make_product
    from tests.factories.commerce import add_to_cart, checkout, order_row

    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db, amount_cents=5000)[1])
    order = order_row(db, checkout(shop)["order_number"])
    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order.id, 100)
    assert (exc.value.code, exc.value.status) == ("order_not_refundable", 409)


def test_free_orders_have_nothing_to_refund(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    from tests.factories import login, make_product
    from tests.factories.commerce import add_to_cart, checkout, order_row

    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db, amount_cents=0)[1])
    order = order_row(db, checkout(shop)["order_number"])
    assert order.status == "paid"
    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order.id, 1)
    assert exc.value.code == "order_not_refundable"


def test_unknown_order_and_bad_input(db: Session, fake: FakeProvider, admin: CurrentUser) -> None:
    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, 999_999, 100)
    assert (exc.value.code, exc.value.status) == ("order_not_found", 404)
    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, 999_999, 0)
    assert exc.value.code == "invalid_amount"
    with pytest.raises(AppError) as exc:
        refunds.create_refund(db, fake, admin, order_id=1, amount_cents=1, reason="", idempotency_key=None, now=NOW)
    assert exc.value.code == "idempotency_key_required"


def test_system_admin_refunds_have_no_actor(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    from app.auth.deps import MCP_ADMIN

    order = paid_order(shop, db, fake, amount_cents=5000)
    body = refund(db, fake, MCP_ADMIN, order.id, 500).body
    assert body["created_by"] is None
    key = db.execute(text("SELECT user_id, scope FROM idempotency_keys WHERE endpoint LIKE 'POST /admin%'")).one()
    assert tuple(key) == (None, "admin:0")


def test_settle_is_idempotent(shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    body = refund(db, fake, admin, order.id, 5000).body
    again = refunds.settle(
        db, refund_id=body["id"], status="succeeded", provider_refund_id=body["provider_refund_id"], actor=None, now=NOW
    )
    late_failure = refunds.settle(
        db, refund_id=body["id"], status="failed", provider_refund_id=None, actor=None, now=NOW
    )
    assert again.status == late_failure.status == "succeeded"
    assert len(emails(db, "refund")) == 1
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'refund.succeeded'")).scalar_one() == 1
