"""Two cards saved for the same user at the same moment (two checkouts' webhooks): both are
saved, exactly one becomes the default (the card entered at checkout replaces an older
default), and neither job fails on the one-default index."""

import threading

from sqlalchemy import text

from app.db import new_session
from app.domain.pricing import OrderTotals
from app.payments.provider import CardDetails
from app.repositories import orders as orders_repo
from app.services import webhooks
from tests.factories import make_user


def test_concurrent_first_cards_make_exactly_one_default(committed_db: None) -> None:
    with new_session() as s:
        user = make_user(s)
        order = orders_repo.insert_order(
            s,
            user_id=user,
            kind="checkout",
            totals=OrderTotals((), 0, 0, 0, 0),
            cart_id=None,
            discount_id=None,
            billing_address=None,
            tax_detail=None,
        )
        s.commit()

    start = threading.Barrier(2, timeout=30)
    errors: list[BaseException] = []

    def save(pm: str) -> None:
        try:
            with new_session() as s:
                start.wait()
                webhooks._save_card(
                    s,
                    {"payment_method": pm},
                    order=order,
                    provider="fake",
                    card=CardDetails(pm, "visa", "4242", 12, 2030),
                )
                s.commit()
        except BaseException as exc:
            errors.append(exc)
            start.abort()

    threads = [threading.Thread(target=save, args=(pm,)) for pm in ("pm_a", "pm_b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    with new_session() as s:
        rows = s.execute(
            text("SELECT provider_payment_method_id, is_default FROM payment_methods WHERE user_id = :u"), {"u": user}
        ).all()
    assert sorted(r.provider_payment_method_id for r in rows) == ["pm_a", "pm_b"]
    assert sum(1 for r in rows if r.is_default) == 1


def test_concurrent_new_cards_replace_an_existing_default_exactly_once(committed_db: None) -> None:
    with new_session() as s:
        user = make_user(s)
        s.execute(
            text(
                "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4, is_default)"
                " VALUES (:u, 'fake', 'pm_old', 'visa', '1111', true)"
            ),
            {"u": user},
        )
        order = orders_repo.insert_order(
            s,
            user_id=user,
            kind="checkout",
            totals=OrderTotals((), 0, 0, 0, 0),
            cart_id=None,
            discount_id=None,
            billing_address=None,
            tax_detail=None,
        )
        s.commit()

    start = threading.Barrier(2, timeout=30)
    errors: list[BaseException] = []

    def save(pm: str) -> None:
        try:
            with new_session() as s:
                start.wait()
                webhooks._save_card(
                    s,
                    {"payment_method": pm},
                    order=order,
                    provider="fake",
                    card=CardDetails(pm, "visa", "4242", 12, 2030),
                )
                s.commit()
        except BaseException as exc:
            errors.append(exc)
            start.abort()

    threads = [threading.Thread(target=save, args=(pm,)) for pm in ("pm_new_a", "pm_new_b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    with new_session() as s:
        rows = s.execute(
            text("SELECT provider_payment_method_id, is_default FROM payment_methods WHERE user_id = :u"), {"u": user}
        ).all()
    assert sorted(r.provider_payment_method_id for r in rows) == ["pm_new_a", "pm_new_b", "pm_old"]
    defaults = [r.provider_payment_method_id for r in rows if r.is_default]
    assert len(defaults) == 1 and defaults[0] in ("pm_new_a", "pm_new_b")
