"""services/redemptions against real rows: sold codes are honoured after the catalog changes,
fulfilment shortages don't fail the redemption, and failures leave the code unused."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.sessions import CurrentUser
from app.errors import AppError
from app.services import redemptions
from tests.factories import make_product, make_user
from tests.factories.commerce import jobs_of
from tests.factories.promotions import idem_key, make_redeem_code

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def customer(db: Session) -> CurrentUser:
    uid = make_user(db)
    return CurrentUser(uid, f"u{uid}@example.com", "Customer", "customer", True, 0)


def test_code_for_a_since_retired_price_is_still_honoured(db: Session) -> None:
    product, price = make_product(db, name="Old Name")
    code = make_redeem_code(db, price)
    db.execute(text("UPDATE prices SET active = false WHERE id = :p"), {"p": price})
    db.execute(text("UPDATE products SET status = 'archived', name = 'New Name' WHERE id = :p"), {"p": product})
    result = redemptions.redeem(db, customer(db), code=code, idempotency_key=idem_key(), now=NOW)
    assert result.status_code == 201 and result.body["product_name"] == "New Name"
    assert result.body["order_status"] == "paid"


def test_empty_key_pool_still_pays_and_flags_a_shortage(db: Session) -> None:
    _, price = make_product(db, license=True)
    code = make_redeem_code(db, price)
    result = redemptions.redeem(db, customer(db), code=code, idempotency_key=idem_key(), now=NOW)
    assert result.body["order_status"] == "paid"
    (job,) = jobs_of(db, "license_key_shortage")
    assert job.payload["order_number"] == result.body["order_number"]


def test_confusable_input_finds_the_code(db: Session) -> None:
    _, price = make_product(db)
    make_redeem_code(db, price, code="0011-ABCD-EFGH-JKMN")
    typed = "ooil abcd efgh jkmn"
    result = redemptions.redeem(db, customer(db), code=typed, idempotency_key=idem_key(), now=NOW)
    assert result.body["code"] == "0011-ABCD-EFGH-JKMN"
    assert datetime.fromisoformat(result.body["redeemed_at"]) == NOW


def test_failure_after_the_claim_rolls_the_claim_back(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _, price = make_product(db)
    code = make_redeem_code(db, price)
    user = customer(db)

    def boom(*args: object, **kwargs: object) -> bool:
        raise RuntimeError("fulfilment exploded")

    monkeypatch.setattr(redemptions.fulfilment, "mark_order_paid", boom)
    with pytest.raises(RuntimeError):
        redemptions.redeem(db, user, code=code, idempotency_key=idem_key(), now=NOW)
    row = db.execute(text("SELECT redeemed_at, order_id FROM redeem_codes WHERE code = :c"), {"c": code}).one()
    assert (row.redeemed_at, row.order_id) == (None, None)
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 0

    monkeypatch.undo()
    assert redemptions.redeem(db, user, code=code, idempotency_key=idem_key(), now=NOW).status_code == 201


def test_blank_code_is_not_found(db: Session) -> None:
    with pytest.raises(AppError) as exc:
        redemptions.redeem(db, customer(db), code="   ", idempotency_key=idem_key(), now=NOW)
    assert (exc.value.code, exc.value.status) == ("code_not_found", 404)
