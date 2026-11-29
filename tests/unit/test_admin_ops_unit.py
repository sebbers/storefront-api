"""Admin ops pure pieces: LIKE escaping, cursor validation, timeline merging."""

from datetime import UTC, datetime, timedelta

import pytest

from app.errors import AppError
from app.pagination import encode_cursor
from app.repositories.admin_ops import like_escape
from app.services.admin_ops import _decode, build_timeline

T = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [("abc", "abc"), ("50%", "50\\%"), ("a_b", "a\\_b"), ("back\\slash", "back\\\\slash"), ("%_\\", "\\%\\_\\\\")],
)
def test_like_escape(raw: str, escaped: str) -> None:
    assert like_escape(raw) == escaped


def test_decode_round_trips_each_key_kind() -> None:
    assert _decode(None, "t", "ts") is None
    assert _decode(encode_cursor("t", T.isoformat(), 5), "t", "ts") == (T, 5)
    assert _decode(encode_cursor("t", 1200, 5), "t", "int") == (1200, 5)
    assert _decode(encode_cursor("t", None, 5), "t", "none") == (None, 5)


@pytest.mark.parametrize(
    ("cursor", "key"),
    [
        (encode_cursor("other", T.isoformat(), 5), "ts"),  # another list or sort
        (encode_cursor("t", "not a time", 5), "ts"),
        (encode_cursor("t", 5, 5), "ts"),
        (encode_cursor("t", "5", 5), "int"),
        (encode_cursor("t", True, 5), "int"),
        (encode_cursor("t", 5, "5"), "int"),
        (encode_cursor("t", 5), "int"),
        ("%%%", "int"),
    ],
)
def test_decode_rejects_bad_cursors(cursor: str, key: str) -> None:
    with pytest.raises(AppError) as exc:
        _decode(cursor, "t", key)
    assert exc.value.code == "invalid_cursor" and exc.value.field == "after"


def test_timeline_merges_sources_oldest_first_with_stable_ties() -> None:
    order = {"id": 1, "created_at": T, "kind": "checkout", "total_cents": 4900, "currency": "USD"}
    payments = [
        {
            "id": 10,
            "created_at": T,
            "provider": "fake",
            "provider_payment_id": "pi_1",
            "amount_cents": 4900,
            "currency": "USD",
            "status": "succeeded",
        }
    ]
    refunds = [
        {
            "id": 30,
            "created_at": T + timedelta(days=2),
            "payment_id": 10,
            "amount_cents": 100,
            "currency": "USD",
            "reason": "",
            "status": "pending",
            "created_by": 7,
        }
    ]
    audit_rows = [
        {
            "id": 101,
            "created_at": T + timedelta(minutes=5),
            "action": "order.paid",
            "entity_type": "order",
            "entity_id": 1,
            "actor_id": None,
            "actor_email": None,
            "before": {"status": "pending"},
            "after": {"status": "paid"},
            "request_id": None,
        },
        {
            "id": 100,
            "created_at": T + timedelta(minutes=5),
            "action": "payment.succeeded",
            "entity_type": "payment",
            "entity_id": 10,
            "actor_id": None,
            "actor_email": None,
            "before": None,
            "after": None,
            "request_id": "r1",
        },
    ]
    webhook_rows = [
        {
            "id": 50,
            "received_at": T + timedelta(minutes=5),
            "type": "payment_intent.succeeded",
            "provider": "stripe",
            "event_id": "evt_1",
            "object_id": "pi_1",
            "processed_at": T + timedelta(minutes=5),
            "attempts": 1,
            "last_error": None,
        }
    ]
    timeline = build_timeline(order, payments, refunds, audit_rows, webhook_rows)
    assert [(e.source, e.action) for e in timeline] == [
        ("order", "order.created"),
        ("payment", "payment.created"),
        ("webhook", "payment_intent.succeeded"),
        ("audit", "payment.succeeded"),
        ("audit", "order.paid"),
        ("refund", "refund.created"),
    ]
    assert timeline[2].detail["processed_at"] == (T + timedelta(minutes=5)).isoformat()
    assert timeline[-1].actor_id == 7
    assert timeline[3].detail == {"before": None, "after": None, "request_id": "r1"}
