"""Payments (one row per provider PaymentIntent), off-session charge attempts, the user's
provider customer id, cards saved at checkout, and the webhook inbox. SQL only."""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count


@dataclass(frozen=True)
class Payment:
    id: int
    order_id: int
    provider: str
    provider_payment_id: str
    amount_cents: int
    currency: str
    status: str
    failure_code: str | None
    failure_message: str | None
    created_at: datetime
    client_secret: str | None = None


_COLUMNS = (
    "id, order_id, provider, provider_payment_id, amount_cents, currency, status,"
    " failure_code, failure_message, created_at, client_secret"
)


def _payment(r: Row[Any]) -> Payment:
    return Payment(
        id=r.id,
        order_id=r.order_id,
        provider=r.provider,
        provider_payment_id=r.provider_payment_id,
        amount_cents=int(r.amount_cents),
        currency=r.currency,
        status=r.status,
        failure_code=r.failure_code,
        failure_message=r.failure_message,
        created_at=r.created_at,
        client_secret=r.client_secret,
    )


def insert(
    session: Session,
    *,
    order_id: int,
    provider: str,
    provider_payment_id: str,
    amount_cents: int,
    currency: str,
    status: str,
) -> Payment:
    """Insert, or return the existing row for this intent: a retried checkout or a webhook that
    got here first must not create a second payment for the same intent."""
    session.execute(
        text(
            """
            INSERT INTO payments (order_id, provider, provider_payment_id, amount_cents, currency, status)
            VALUES (:order_id, :provider, :pid, :amount, :currency, :status)
            ON CONFLICT (provider, provider_payment_id) DO NOTHING
            """
        ),
        {
            "order_id": order_id,
            "provider": provider,
            "pid": provider_payment_id,
            "amount": amount_cents,
            "currency": currency,
            "status": status,
        },
    )
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payments WHERE provider = :provider AND provider_payment_id = :pid"),
        {"provider": provider, "pid": provider_payment_id},
    ).one()
    return _payment(row)


def get(session: Session, payment_id: int) -> Payment | None:
    row = session.execute(text(f"SELECT {_COLUMNS} FROM payments WHERE id = :id"), {"id": payment_id}).one_or_none()
    return _payment(row) if row is not None else None


def find_by_provider_id(session: Session, provider: str, provider_payment_id: str) -> Payment | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payments WHERE provider = :provider AND provider_payment_id = :pid"),
        {"provider": provider, "pid": provider_payment_id},
    ).one_or_none()
    return _payment(row) if row is not None else None


def lock_by_provider_id(session: Session, provider: str, provider_payment_id: str) -> Payment | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payments WHERE provider = :provider AND provider_payment_id = :pid FOR UPDATE"),
        {"provider": provider, "pid": provider_payment_id},
    ).one_or_none()
    return _payment(row) if row is not None else None


def set_status(
    session: Session,
    payment_id: int,
    status: str,
    *,
    now: datetime,
    failure_code: str | None = None,
    failure_message: str | None = None,
) -> None:
    session.execute(
        text(
            "UPDATE payments SET status = :status, failure_code = :code, failure_message = :msg,"
            " updated_at = :now WHERE id = :id"
        ),
        {"status": status, "code": failure_code, "msg": failure_message, "now": now, "id": payment_id},
    )


def for_order(session: Session, order_id: int) -> list[Payment]:
    rows = session.execute(
        text(f"SELECT {_COLUMNS} FROM payments WHERE order_id = :id ORDER BY id"), {"id": order_id}
    ).all()
    return [_payment(r) for r in rows]


def latest_for_order(session: Session, order_id: int) -> Payment | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payments WHERE order_id = :id ORDER BY id DESC LIMIT 1"), {"id": order_id}
    ).one_or_none()
    return _payment(row) if row is not None else None


def succeeded_for_order(session: Session, order_id: int) -> Payment | None:
    """The payment that collected the order's money (one intent per order; the newest wins)."""
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payments WHERE order_id = :id AND status = 'succeeded' ORDER BY id DESC LIMIT 1"),
        {"id": order_id},
    ).one_or_none()
    return _payment(row) if row is not None else None


def lock(session: Session, payment_id: int) -> Payment | None:
    """SELECT ... FOR UPDATE: refunds of one payment are serialized on this row (C4)."""
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payments WHERE id = :id FOR UPDATE"), {"id": payment_id}
    ).one_or_none()
    return _payment(row) if row is not None else None


def set_client_secret(session: Session, payment_id: int, client_secret: str) -> None:
    """Keep the client secret of an off-session charge that needs the customer (3D Secure)."""
    session.execute(
        text("UPDATE payments SET client_secret = :secret WHERE id = :id AND client_secret IS DISTINCT FROM :secret"),
        {"secret": client_secret, "id": payment_id},
    )


@dataclass(frozen=True)
class PendingAction:
    """An unpaid order whose newest payment waits for the customer (3D Secure)."""

    order_id: int
    order_number: str
    amount_cents: int
    currency: str
    client_secret: str
    provider_payment_id: str


def pending_actions(session: Session, order_ids: list[int]) -> dict[int, PendingAction]:
    """For each unpaid order in `order_ids` whose NEWEST payment is requires_action with a
    client secret: what the frontend needs to call stripe.confirmCardPayment."""
    if not order_ids:
        return {}
    rows = session.execute(
        text(
            """
            SELECT o.id AS order_id, o.number, o.total_cents, o.currency, p.client_secret, p.provider_payment_id
              FROM orders o
              JOIN LATERAL (SELECT status, client_secret, provider_payment_id FROM payments
                             WHERE order_id = o.id ORDER BY id DESC LIMIT 1) p ON true
             WHERE o.id = ANY(:ids) AND o.status IN ('pending', 'failed')
               AND p.status = 'requires_action' AND p.client_secret IS NOT NULL
            """
        ),
        {"ids": order_ids},
    ).all()
    return {
        int(r.order_id): PendingAction(
            int(r.order_id),
            r.number,
            int(r.total_cents),
            str(r.currency).strip(),
            r.client_secret,
            r.provider_payment_id,
        )
        for r in rows
    }


# --- off-session charge attempts (charge_attempts) ---------------------------------------
# Written and committed BEFORE the provider is called, so a crash between charging and
# recording leaves a row naming the exact request (idempotency key, card, amount) to replay.


@dataclass(frozen=True)
class ChargeAttempt:
    id: int
    order_id: int
    attempt: int
    provider: str
    provider_payment_method_id: str
    amount_cents: int
    currency: str
    request_key: str | None
    provider_payment_id: str | None
    created_at: datetime
    recorded_at: datetime | None
    abandoned_at: datetime | None = None

    @property
    def unrecorded(self) -> bool:
        """Committed before charging, but no outcome known: replay it (or settle it) first."""
        return self.provider_payment_id is None and self.abandoned_at is None


_ATTEMPT_COLUMNS = (
    "id, order_id, attempt, provider, provider_payment_method_id, amount_cents, currency, request_key,"
    " provider_payment_id, created_at, recorded_at, abandoned_at"
)


def _attempt(r: Row[Any]) -> ChargeAttempt:
    return ChargeAttempt(
        id=int(r.id),
        order_id=int(r.order_id),
        attempt=int(r.attempt),
        provider=r.provider,
        provider_payment_method_id=r.provider_payment_method_id,
        amount_cents=int(r.amount_cents),
        currency=str(r.currency).strip(),
        request_key=r.request_key,
        provider_payment_id=r.provider_payment_id,
        created_at=r.created_at,
        recorded_at=r.recorded_at,
        abandoned_at=r.abandoned_at,
    )


def insert_attempt(
    session: Session,
    *,
    order_id: int,
    attempt: int,
    provider: str,
    provider_payment_method_id: str,
    amount_cents: int,
    currency: str,
    now: datetime,
    request_key: str | None = None,
) -> ChargeAttempt:
    """A new attempt, or (with `request_key`) the attempt that key already made."""
    new_id = session.execute(
        text(
            """
            INSERT INTO charge_attempts (order_id, attempt, provider, provider_payment_method_id, amount_cents,
                                         currency, request_key, created_at)
            VALUES (:order_id, :attempt, :provider, :pm, :amount, :currency, :request_key, :now)
            ON CONFLICT (order_id, request_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "order_id": order_id,
            "attempt": attempt,
            "provider": provider,
            "pm": provider_payment_method_id,
            "amount": amount_cents,
            "currency": currency,
            "request_key": request_key,
            "now": now,
        },
    ).scalar()
    found = get_attempt(session, int(new_id)) if new_id is not None else None
    if found is None and request_key is not None:
        found = attempt_for_request(session, order_id, request_key)
    assert found is not None
    return found


def latest_attempt(session: Session, order_id: int) -> ChargeAttempt | None:
    row = session.execute(
        text(f"SELECT {_ATTEMPT_COLUMNS} FROM charge_attempts WHERE order_id = :id ORDER BY id DESC LIMIT 1"),
        {"id": order_id},
    ).one_or_none()
    return _attempt(row) if row is not None else None


def attempt_for_request(session: Session, order_id: int, request_key: str) -> ChargeAttempt | None:
    row = session.execute(
        text(f"SELECT {_ATTEMPT_COLUMNS} FROM charge_attempts WHERE order_id = :id AND request_key = :key"),
        {"id": order_id, "key": request_key},
    ).one_or_none()
    return _attempt(row) if row is not None else None


def get_attempt(session: Session, attempt_id: int) -> ChargeAttempt | None:
    row = session.execute(
        text(f"SELECT {_ATTEMPT_COLUMNS} FROM charge_attempts WHERE id = :id"), {"id": attempt_id}
    ).one_or_none()
    return _attempt(row) if row is not None else None


def attempt_for_intent(session: Session, provider: str, provider_payment_id: str) -> ChargeAttempt | None:
    row = session.execute(
        text(
            f"SELECT {_ATTEMPT_COLUMNS} FROM charge_attempts WHERE provider = :provider AND provider_payment_id = :pid"
            " ORDER BY id DESC LIMIT 1"
        ),
        {"provider": provider, "pid": provider_payment_id},
    ).one_or_none()
    return _attempt(row) if row is not None else None


def record_attempt(
    session: Session, attempt_id: int, *, order_id: int, provider_payment_id: str, now: datetime
) -> bool:
    """Tie the attempt to the provider's intent (once: the first id recorded wins). False if the
    attempt is not this order's or already names another intent."""
    return (
        execute_count(
            session,
            text(
                """
                UPDATE charge_attempts
                   SET provider_payment_id = :pid, recorded_at = coalesce(recorded_at, :now)
                 WHERE id = :id AND order_id = :order_id
                   AND (provider_payment_id IS NULL OR provider_payment_id = :pid)
                """
            ),
            {"id": attempt_id, "order_id": order_id, "pid": provider_payment_id, "now": now},
        )
        == 1
    )


def abandon_attempt(session: Session, attempt_id: int, *, now: datetime) -> bool:
    """Mark an unrecorded attempt as one that never created an intent. False if it was
    recorded meanwhile (a webhook named its intent) or already abandoned."""
    return (
        execute_count(
            session,
            text(
                "UPDATE charge_attempts SET abandoned_at = :now"
                " WHERE id = :id AND provider_payment_id IS NULL AND abandoned_at IS NULL"
            ),
            {"id": attempt_id, "now": now},
        )
        == 1
    )


def lock_attempt(session: Session, attempt_id: int) -> ChargeAttempt | None:
    row = session.execute(
        text(f"SELECT {_ATTEMPT_COLUMNS} FROM charge_attempts WHERE id = :id FOR UPDATE"), {"id": attempt_id}
    ).one_or_none()
    return _attempt(row) if row is not None else None


def set_customer_id(session: Session, user_id: int, customer_id: str) -> str:
    """Store the provider customer id unless one is already set; returns the stored one."""
    session.execute(
        text("UPDATE users SET stripe_customer_id = :c WHERE id = :id AND stripe_customer_id IS NULL"),
        {"c": customer_id, "id": user_id},
    )
    return str(
        session.execute(text("SELECT stripe_customer_id FROM users WHERE id = :id"), {"id": user_id}).scalar_one()
    )


# --- saved cards (payment_methods) -------------------------------------------------------
# Checkout saves the card a subscription will be charged with; the subscriptions track owns
# listing, switching and removing them.


def insert_payment_method(
    session: Session,
    *,
    user_id: int,
    provider: str,
    provider_payment_method_id: str,
    brand: str,
    last4: str,
    exp_month: int,
    exp_year: int,
) -> int | None:
    """Insert a card once. Returns the new row id, or None if it was already saved."""
    row = session.execute(
        text(
            """
            INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4,
                                         exp_month, exp_year)
            VALUES (:uid, :provider, :pm, :brand, :last4, :exp_month, :exp_year)
            ON CONFLICT (provider_payment_method_id) DO NOTHING
            RETURNING id
            """
        ),
        {
            "uid": user_id,
            "provider": provider,
            "pm": provider_payment_method_id,
            "brand": brand,
            "last4": last4,
            "exp_month": exp_month,
            "exp_year": exp_year,
        },
    ).scalar()
    return int(row) if row is not None else None


def reattach_payment_method(
    session: Session, payment_method_id: int, *, user_id: int, brand: str, last4: str, exp_month: int, exp_year: int
) -> bool:
    """Bring back the user's own removed card (entered again at checkout, attached to their
    provider customer again)."""
    return (
        execute_count(
            session,
            text(
                """
                UPDATE payment_methods
                   SET detached_at = NULL, brand = :brand, last4 = :last4, exp_month = :m, exp_year = :y
                 WHERE id = :id AND user_id = :uid AND detached_at IS NOT NULL
                """
            ),
            {"id": payment_method_id, "uid": user_id, "brand": brand, "last4": last4, "m": exp_month, "y": exp_year},
        )
        == 1
    )


def make_default_if_none(session: Session, *, user_id: int, payment_method_id: int) -> bool:
    """Make this card the user's default unless they already have a live one. The partial
    unique index payment_methods_one_default is the backstop against a concurrent insert."""
    return (
        execute_count(
            session,
            text(
                """
                UPDATE payment_methods SET is_default = true
                 WHERE id = :id AND user_id = :uid AND detached_at IS NULL
                   AND NOT EXISTS (SELECT 1 FROM payment_methods
                                    WHERE user_id = :uid AND is_default AND detached_at IS NULL)
                """
            ),
            {"id": payment_method_id, "uid": user_id},
        )
        == 1
    )


@dataclass(frozen=True)
class SavedCard:
    id: int
    user_id: int
    is_default: bool
    detached: bool


def find_payment_method(session: Session, provider_payment_method_id: str) -> SavedCard | None:
    row = session.execute(
        text(
            "SELECT id, user_id, is_default, detached_at IS NOT NULL AS detached FROM payment_methods"
            " WHERE provider_payment_method_id = :pm"
        ),
        {"pm": provider_payment_method_id},
    ).one_or_none()
    return SavedCard(int(row.id), int(row.user_id), bool(row.is_default), bool(row.detached)) if row else None


def make_default(session: Session, *, user_id: int, payment_method_id: int) -> bool:
    """Make this live card the user's default, replacing any other. Two statements (clear, then
    set) because the one-default index is checked row by row. A concurrent default for the same
    user surfaces as an IntegrityError on the second; the caller retries in a savepoint."""
    session.execute(
        text(
            "UPDATE payment_methods SET is_default = false"
            " WHERE user_id = :uid AND is_default AND id <> :id AND detached_at IS NULL"
        ),
        {"uid": user_id, "id": payment_method_id},
    )
    return (
        execute_count(
            session,
            text(
                "UPDATE payment_methods SET is_default = true WHERE id = :id AND user_id = :uid AND detached_at IS NULL"
            ),
            {"id": payment_method_id, "uid": user_id},
        )
        == 1
    )


# --- webhook inbox (webhook_events) ------------------------------------------------------
# Provider events live with payments: there is no separate repository for them in this track.


@dataclass(frozen=True)
class StoredEvent:
    id: int
    provider: str
    event_id: str
    type: str
    payload: dict[str, Any]
    processed_at: datetime | None
    attempts: int


def insert_event(session: Session, *, provider: str, event_id: str, type: str, payload: dict[str, Any]) -> int | None:
    """Store a received event once. Returns the new row id, or None for a redelivery (C1)."""
    row = session.execute(
        text(
            """
            INSERT INTO webhook_events (provider, event_id, type, payload)
            VALUES (:provider, :event_id, :type, CAST(:payload AS jsonb))
            ON CONFLICT (provider, event_id) DO NOTHING
            RETURNING id
            """
        ),
        {"provider": provider, "event_id": event_id, "type": type, "payload": json.dumps(payload)},
    ).scalar()
    return int(row) if row is not None else None


def event_row_id(session: Session, *, provider: str, event_id: str) -> int | None:
    value = session.execute(
        text("SELECT id FROM webhook_events WHERE provider = :provider AND event_id = :event_id"),
        {"provider": provider, "event_id": event_id},
    ).scalar()
    return int(value) if value is not None else None


def get_event(session: Session, webhook_event_id: int) -> StoredEvent | None:
    """Read without locking (to decide what to fetch from the provider before locking)."""
    row = session.execute(
        text("SELECT id, provider, event_id, type, payload, processed_at, attempts FROM webhook_events WHERE id = :id"),
        {"id": webhook_event_id},
    ).one_or_none()
    if row is None:
        return None
    return StoredEvent(row.id, row.provider, row.event_id, row.type, row.payload, row.processed_at, row.attempts)


def lock_event(session: Session, webhook_event_id: int) -> StoredEvent | None:
    row = session.execute(
        text(
            "SELECT id, provider, event_id, type, payload, processed_at, attempts"
            " FROM webhook_events WHERE id = :id FOR UPDATE"
        ),
        {"id": webhook_event_id},
    ).one_or_none()
    if row is None:
        return None
    return StoredEvent(row.id, row.provider, row.event_id, row.type, row.payload, row.processed_at, row.attempts)


def mark_event_processed(session: Session, webhook_event_id: int, *, now: datetime, note: str | None = None) -> None:
    """`note` stays in last_error for an event that was handled by flagging it for review."""
    session.execute(
        text(
            "UPDATE webhook_events SET processed_at = :now, attempts = attempts + 1, last_error = :note WHERE id = :id"
        ),
        {"now": now, "note": note[:4000] if note else None, "id": webhook_event_id},
    )


def latest_applied_event_created(
    session: Session, provider: str, intent_id: str, *, types: list[str], exclude_id: int
) -> int | None:
    """The newest provider `created` time (Unix seconds) among the already processed events of
    `types` for this intent, or None if none carries one. The caller holds the payment lock,
    so events for one intent are processed one at a time and this read is current."""
    value = session.execute(
        text(
            """
            SELECT max(CASE WHEN jsonb_typeof(payload->'created') = 'number'
                            THEN (payload->>'created')::bigint END)
              FROM webhook_events
             WHERE provider = :provider
               AND processed_at IS NOT NULL
               AND id <> :exclude
               AND type = ANY(:types)
               AND payload->'data'->'object'->>'id' = :intent
            """
        ),
        {"provider": provider, "intent": intent_id, "types": types, "exclude": exclude_id},
    ).scalar()
    return int(value) if value is not None else None


def mark_event_failed(session: Session, webhook_event_id: int, error: str) -> None:
    session.execute(
        text("UPDATE webhook_events SET attempts = attempts + 1, last_error = :err WHERE id = :id"),
        {"err": error[:4000], "id": webhook_event_id},
    )
