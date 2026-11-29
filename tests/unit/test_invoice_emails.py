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
    "order_url": "https://shop.example/account/orders/SF-10042",
}


def test_subject_and_body() -> None:
    subject, text, html = invoice_payment_failed.render(CONTEXT)
    assert subject == "We couldn't charge your 2026-10 usage invoice ($80.00)"
    assert text.startswith("Hi Meg,")
    assert "Your card was declined." in text
    assert "SF-10042" in text
    assert "https://shop.example/account/payment-methods" in text
    assert 'href="https://shop.example/account/payment-methods"' in html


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
def test_copy_does_not_promise_an_automatic_retry(code: str) -> None:
    """Nothing retries a failed invoice charge on its own (no dunning, no pay-invoice
    endpoint): the email asks the customer to get in touch instead of promising one."""
    _, text, _ = invoice_payment_failed.render({**CONTEXT, "reason_code": code})
    lowered = text.lower()
    assert "take care of the rest" not in lowered
    assert "we'll retry" not in lowered and "automatically" not in lowered
    assert "Reply to this email" in text
    assert "stays open" in text
