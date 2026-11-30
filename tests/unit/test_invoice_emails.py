"""The invoice_payment_failed email."""

import pytest

from app.emails.templates import invoice_payment_failed

CONTEXT = {
    "customer_name": "Meg",
    "period": "2026-10",
    "order_number": "SF-10042",
    "total": "$80.00",
    "reason_code": "card_declined",
    "reason": "Your card was declined.",
    "payment_methods_url": "https://shop.example/account/payment-methods",
    "invoices_url": "https://shop.example/account/invoices",
    "order_url": "https://shop.example/account/orders/SF-10042",
    "next_retry_at": "2026-11-02T01:00:00+00:00",
    "final": False,
}


def test_subject_and_body() -> None:
    subject, text, html = invoice_payment_failed.render(CONTEXT)
    assert subject == "We couldn't charge your 2026-10 usage invoice ($80.00)"
    assert text.startswith("Hi Meg,")
    assert "Your card was declined." in text
    assert "SF-10042" in text
    assert "We'll try again on November 2, 2026." in text
    assert "https://shop.example/account/invoices" in text
    assert 'href="https://shop.example/account/invoices"' in html


def test_no_card_wording_and_escaping() -> None:
    _, text, html = invoice_payment_failed.render(
        {**CONTEXT, "reason_code": "no_payment_method", "customer_name": "<b>Eve</b>"}
    )
    assert "We don't have a card on file for you." in text
    assert "<b>Eve</b>" not in html
    assert "&lt;b&gt;Eve&lt;/b&gt;" in html


def test_unknown_reason_falls_back_to_the_provider_message() -> None:
    _, text, _ = invoice_payment_failed.render({**CONTEXT, "reason_code": "expired_card", "reason": "Card expired."})
    assert "Card expired." in text


@pytest.mark.parametrize("code", ["no_payment_method", "card_declined", "authentication_required"])
def test_without_a_next_retry_nothing_is_promised(code: str) -> None:
    _, text, _ = invoice_payment_failed.render({**CONTEXT, "reason_code": code, "next_retry_at": None})
    assert "try again" not in text.lower() and "stays open" in text


def test_final_email_after_the_last_retry() -> None:
    _, text, _ = invoice_payment_failed.render({**CONTEXT, "next_retry_at": None, "final": True})
    assert "won't try again automatically" in text and "pay it from your account" in text


def test_authentication_required_asks_to_confirm() -> None:
    subject, _, html = invoice_payment_failed.render({**CONTEXT, "reason_code": "authentication_required"})
    assert subject.startswith("Confirm the payment") and "Confirm payment" in html
