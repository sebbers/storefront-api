"""Dunning, subscription-canceled and trial-ending email templates."""

import pytest

from app.emails import load_template

URL = "http://localhost:3000/account/subscriptions"


def dunning(reason: str, **extra: object) -> tuple[str, str, str]:
    return load_template("dunning")(
        {
            "name": "Ada",
            "product_name": "Editor <Pro>",
            "amount_cents": 1299,
            "currency": "USD",
            "reason": reason,
            "attempt": 0,
            "next_retry_at": "2031-03-01T12:00:00+00:00",
            "url": URL,
            **extra,
        }
    )


def test_dunning_declined() -> None:
    subject, body, html = dunning("card_declined")
    assert subject == "Your payment for Editor <Pro> didn't go through"
    assert "Hi Ada," in body and "$12.99" in body and "declined" in body
    assert "We'll try again on March 1, 2031." in body
    assert URL in body and URL in html
    assert "Editor &lt;Pro&gt;" in html and "<Pro>" not in html


def test_dunning_authentication_required_reads_like_a_decline() -> None:
    """There's no page to complete 3DS for a renewal, so the email must not promise one: it
    asks for another card, like a decline."""
    subject, body, html = dunning("authentication_required")
    assert subject == "Your payment for Editor <Pro> didn't go through"
    assert "verification" in body and "Update your card" in body
    assert "Confirm payment" not in body and "authenticate the payment" not in body
    assert "Update card" in html


def test_dunning_no_card() -> None:
    subject, body, _ = dunning("no_payment_method", next_retry_at=None)
    assert subject == "Add a card to keep Editor <Pro>"
    assert "try again" not in body


@pytest.mark.parametrize(
    ("reason", "phrase"),
    [
        ("retries_exhausted", "after several tries"),
        ("canceled_at_period_end", "As you asked"),
        ("admin_canceled", "was canceled on"),
    ],
)
def test_subscription_canceled(reason: str, phrase: str) -> None:
    subject, body, html = load_template("subscription_canceled")(
        {"name": "Ada", "product_name": "Studio", "reason": reason, "ended_at": "2031-02-28T12:00:00+00:00", "url": URL}
    )
    assert subject == "Your Studio subscription has ended"
    assert phrase in body and "February 28, 2031" in body
    assert "You won't be charged again" in body and "won&#x27;t" in html


def test_trial_ending() -> None:
    subject, body, _ = load_template("trial_ending")(
        {
            "product_name": "Studio",
            "trial_ends_at": "2031-02-14T12:00:00+00:00",
            "amount_cents": 900,
            "currency": "USD",
            "url": URL,
        }
    )
    assert subject == "Your Studio trial ends on February 14, 2031"
    assert "$9.00" in body and "cancel before the trial ends" in body
